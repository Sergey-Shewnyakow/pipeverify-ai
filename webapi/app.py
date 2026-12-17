"""FastAPI adapter for projects, bounded CSVs and the existing agent cycle."""

from __future__ import annotations

import json
import os
import sqlite3
import csv
import hashlib
import re
import tempfile
from io import StringIO
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import Event, Thread, Lock
from typing import Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

from agents.models import ClarificationReply, OrchestrationResult, ProviderCall, ProviderStats, TraceEvent
from agents.orchestrator import PipelineOrchestrator, can_retry_binding, run_pause, validate_reply
from agents.contract_review import decide_review, prepare_review
from agents.models import ContractDecision, RequirementsSpec
from agents.provider import DemoMockProvider, ProviderConfig, provider_from_config
from backend.demo import demo_pipeline
from backend.models import Column, PipelineSpec, Schema, Source
from backend.run import run_pipeline
from backend.stock_demo import stock_pipeline
from backend.verification import InputError, MAX_SOURCE_BYTES, paid_revenue_oracle, read_source
from backend.verification_engine import VerificationEngine

from .ingest import UploadError, inspect_csv
from .storage import Store
from .deletion import DeletionError, delete_owned, preview_deletion
from .agent_traces import AgentTraceWriter, TracedProvider
from .connectors import (ConnectionInput, make_connector, public_connection,
                         PostgreSQLConnector, ClickHouseConnector)
from airflow_adapter.client import AirflowApiClient, AirflowUnavailable, sanitize_error
from airflow_adapter.exporter import AirflowExporter, AirflowExportError
from airflow_adapter.models import AirflowExportRecord, AirflowState, AirflowTaskStatus, AirflowTestSummary
from airflow_adapter.registry import AirflowRegistry


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class ProjectCreate(BaseModel):
    name: str = Field(min_length=2, max_length=80)

    @field_validator("name")
    @classmethod
    def nonblank(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 2:
            raise ValueError("project name is too short")
        return value


class DeleteConfirmation(BaseModel):
    token: str = Field(pattern=r"^[0-9a-f]{64}$")


class RunCreate(BaseModel):
    task_text: str = Field(min_length=1, max_length=2000)
    source_ids: list[str] = Field(min_length=1, max_length=5)
    demo_fault: str | None = None
    provider_mode: Literal["auto", "mock", "real"] = "auto"
    llm_mode: Literal["qwen", "deepseek", "hybrid"] | None = None
    defer_verification: bool = False
    max_repair_attempts: int = Field(default=3, ge=0, le=3)

    @field_validator("demo_fault")
    @classmethod
    def allowed_fault(cls, value: str | None) -> str | None:
        if value not in {None, "missing_filter", "wrong_join", "wrong_sign",
                         "wrong_grouping", "missing_category"}:
            raise ValueError("unsupported demonstration fault")
        return value


class LegacyAnalystAnswer(BaseModel):
    """Original client format for revising an analyst task."""
    model_config = {"extra": "forbid"}
    task_text: str = Field(min_length=1, max_length=2000)


class DatabaseRevenueRequest(BaseModel):
    postgresql_connection_id: str = Field(pattern=r"^db_[a-f0-9]{32}$")
    clickhouse_connection_id: str = Field(pattern=r"^db_[a-f0-9]{32}$")
    namespace: str = Field(default="public", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
    orders_table: str = Field(default="orders", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
    items_table: str = Field(default="order_items", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


class AirflowExportCreate(BaseModel):
    specification: PipelineSpec
    clickhouse_connection_id: str = Field(pattern=r"^db_[a-f0-9]{32}$")
    schedule: str | None = None


class AirflowConfirmation(BaseModel):
    confirmed: bool


def _display_value(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _display_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_display_value(item) for item in value]
    return value


def _ordered_sources(items: list[dict]) -> list[Source]:
    """Keep the fixed mock contract independent of selection order."""
    sources = [Source.model_validate(item["source"]) for item in items]
    if {source.id for source in sources} == {"orders", "order_items"}:
        sources.sort(key=lambda source: (source.id != "orders", source.id))
    return sources


def _public_run(row: dict) -> dict:
    result = json.loads(row["result_json"]) if row["result_json"] else None
    review = result.get("contract_review") if result else None
    if (row["status"] == "awaiting_confirmation" and result and result.get("requirements")
            and (review is None or not review.get("decision"))):
        review = prepare_review(RequirementsSpec.model_validate(result["requirements"])).model_dump(mode="json")
    pause = result.get("pause") if result else None
    if not pause and row["status"] in {"awaiting_confirmation", "ready_for_verification",
                                       "verification_failed", "needs_clarification", "verification_incomplete"} and result:
        recovered = run_pause(OrchestrationResult.model_validate(result))
        pause = recovered.model_dump(mode="json") if recovered else None
    attempts = result.get("attempts", []) if result else []
    latest = attempts[-1] if attempts else None
    report = latest.get("report") if latest else None
    verification_state = ("not_tested" if report is None else
                          "verified" if report["status"] == "passed" else
                          "check_failed" if report["status"] == "violation" else "inconclusive")
    return {
        "id": row["id"], "project_id": row["project_id"], "run_version": row.get("run_version", 0),
        "can_resume": row["phase"] == "interrupted" and bool(row.get("command_json")),
        "remaining_budget": _remaining_budget(row, result),
        "project_name": row.get("project_name"), "task_text": row["task_text"],
        "source_ids": json.loads(row["source_ids_json"]),
        "mode": row["mode"], "demo_fault": row["demo_fault"],
        "llm_mode": row.get("llm_mode"),
        "max_repair_attempts": row["max_repair_attempts"],
        "defer_verification": bool(row["defer_verification"]),
        "status": row["status"], "phase": row["phase"],
        "verification_state": verification_state,
        "trace": json.loads(row["trace_json"]),
        "requirements": result.get("requirements") if result else None,
        "contract_review": review, "pause": pause,
        "prior_branch_count": len(result.get("prior_branches", [])) if result else 0,
        "errors": result.get("errors", []) if result else [],
        "failure_kind": result.get("failure_kind") if result else None,
        "attempt_count": len(attempts), "version_count": len(result.get("versions", [])) if result else 0,
        "check_count": len(latest["report"]["checks"]) if latest and latest.get("report") else 0,
        "violation_count": sum(check["status"] == "violation" for check in latest["report"]["checks"])
        if latest and latest.get("report") else 0,
        "error": row["error"], "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _remaining_budget(row, result):
    limits = json.loads(row.get("limits_json") or "{}")
    usage = json.loads(row.get("usage_json") or "{}") or (result or {}).get("provider_stats", {})
    tokens = usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
    elapsed = max(usage.get("active_seconds", 0), usage.get("duration_ms", 0) / 1000)
    return {
        "repairs": (result or {}).get("remaining_repairs") if (result or {}).get("remaining_repairs") is not None
                   else max(0, row["max_repair_attempts"] - max(0, len((result or {}).get("versions", [])) - 1)),
        "requests": max(0, limits["max_requests"] - usage.get("requests", 0)) if limits else None,
        "tokens": max(0, limits["max_total_tokens"] - tokens) if limits else None,
        "seconds": max(0, limits["max_elapsed_seconds"] - elapsed) if limits else None,
        "cost_usd": str(max(Decimal(0), Decimal(limits["max_cost_usd"]) - Decimal(usage.get("cost_usd") or "0")))
                    if limits.get("max_cost_usd") is not None else None,
    }


def _config_for(mode: str, llm_mode: str | None = None) -> ProviderConfig:
    if mode in {"demo_fixture", "mock_uploaded"}:
        return ProviderConfig(provider="mock", model="teaching-mock-v1")
    configured = ProviderConfig.from_env(profile=llm_mode) if llm_mode else ProviderConfig.from_env()
    if mode == "llm" and configured.provider == "mock":
        raise ValueError("Real LLM is not configured")
    return configured


class _Cancelled(Exception):
    pass


def create_app(data_root: Path | None = None) -> FastAPI:
    try:
        from dotenv import load_dotenv
        load_dotenv(override=False)
    except ImportError:
        pass
    root = data_root or Path(os.getenv("PIPEVERIFY_WEB_DATA_DIR", "local_data"))
    store = Store(root)
    airflow_registry = AirflowRegistry(store.db)
    executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pipeverify-run")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        store.interrupt_owned()
        executor.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="PipeVerify AI API", version="0.1.0", lifespan=lifespan)
    app.state.store = store
    app.state.airflow_registry = airflow_registry
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Content-Type", "X-Run-Version"],
    )

    def project_or_404(project_id: str) -> dict:
        project = store.get_project(project_id)
        if project is None:
            raise HTTPException(404, "Project not found")
        return project

    def run_or_404(run_id: str) -> dict:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, "Run not found")
        return run

    def run_result_or_404(run_id: str) -> dict:
        run = run_or_404(run_id)
        if not run["result_json"]:
            raise HTTPException(404, "Run result is not available yet")
        return json.loads(run["result_json"])

    def claim(run, action, phase, expected, **fields):
        version = store.claim(run, action, phase, expected=expected, **fields)
        if version is None:
            raise HTTPException(409, "Состояние запуска изменилось. Обновите страницу.")
        return version

    inflight_runs: dict[str, int] = {}
    inflight_lock = Lock()

    def submit(run_id: str, version: int) -> None:
        def worker() -> None:
            run = store.get_run(run_id)
            if run is None:
                return
            trace_writer = AgentTraceWriter(store.root, run_id)
            heartbeat_stop = Event()
            heartbeat_thread: Thread | None = None
            try:
                def write(**fields):
                    if not store.worker_update(run_id, version, **fields):
                        raise _Cancelled()

                def check_cancelled():
                    current = store.get_run(run_id)
                    if not current or current["run_version"] != version or current["status"] != "running":
                        raise _Cancelled()

                if run["run_version"] != version or not run["command_json"]:
                    return
                command = json.loads(run["command_json"])
                action = command["action"]
                reply = ClarificationReply.model_validate(command["reply"]) if command.get("reply") else None
                write(expected="queued", status="running")
                def heartbeat() -> None:
                    while not heartbeat_stop.wait(5):
                        store.touch_run(run_id, version)

                heartbeat_thread = Thread(target=heartbeat, name=f"pipeverify-heartbeat-{run_id}",
                                          daemon=True)
                heartbeat_thread.start()
                store.append_activity(run_id, "orchestrator", "operation_started", action)
                source_ids = json.loads(run["source_ids_json"])
                source_items = [store.get_source(run["project_id"], source_id)
                                for source_id in source_ids]
                if any(item is None for item in source_items):
                    raise ValueError("Selected source was removed")
                sources = _ordered_sources(source_items)
                config = (_config_for(run["mode"], run["llm_mode"]) if run.get("llm_mode")
                          else _config_for(run["mode"]))
                if run["limits_json"]:
                    config = config.restore_settings(json.loads(run["limits_json"]))
                else:
                    write(limits_json=json.dumps(config.budget_settings()))
                provider = TracedProvider(
                    DemoMockProvider(demo_fault=run["demo_fault"])
                    if config.provider == "mock" else provider_from_config(config),
                    trace_writer,
                )
                previous = (OrchestrationResult.model_validate_json(run["result_json"])
                            if run["result_json"] else None)
                history = json.loads(run["trace_json"])

                def progress(event: TraceEvent) -> None:
                    check_cancelled()
                    history.append(event.model_dump(mode="json"))
                    write(phase=event.agent, trace_json=json.dumps(history, ensure_ascii=False))
                    if not (event.agent in {"analyst", "architect"}
                            and event.event == "started"):
                        store.append_activity(run_id, event.agent, event.event, event.detail,
                                              occurred_at=event.occurred_at.isoformat())

                def model_call_started(agent: str, model: str) -> None:
                    store.append_activity(run_id, agent, "model_call_started",
                                          "Model request started", model=model)

                def model_call_finished(call: ProviderCall) -> None:
                    trace_writer.usage(call)
                    write(usage_json=orchestrator.workflow.measured.stats.model_dump_json())
                    store.append_activity(
                        run_id, call.agent,
                        "model_call_failed" if call.error_code else "model_call_completed",
                        (("Model request failed" if call.error_code else "Model response received")
                         + (f"; fallback: {call.fallback_reason}" if call.fallback_reason else "")),
                        model=call.model, duration_ms=call.duration_ms,
                        input_tokens=call.prompt_tokens,
                        output_tokens=call.completion_tokens,
                        cost_usd=str(call.cost_usd) if call.cost_usd is not None else None,
                        error_code=call.error_code,
                    )
                def checkpoint(state, stage):
                    write(command_json=json.dumps({"action": "continue", "stage": stage}),
                          result_json=state.model_dump_json(), usage_json=state.provider_stats.model_dump_json(), phase=stage)

                orchestrator = PipelineOrchestrator(
                    config=config, provider=provider, max_repair_attempts=run["max_repair_attempts"],
                    on_call_started=model_call_started, on_call_finished=model_call_finished, on_checkpoint=checkpoint,
                )
                meter = orchestrator.workflow.measured
                meter.before_transport = check_cancelled
                meter.reserve_call = lambda stats: write(usage_json=stats.model_dump_json())
                if run["usage_json"]:
                    budget = ProviderStats.model_validate_json(run["usage_json"])
                    meter.restore(budget)
                    if previous:
                        previous.provider_stats = budget
                directory = store.project_dir(run["project_id"])
                if action == "continue":
                    outcome = orchestrator.continue_checkpoint(previous, directory, command["stage"],
                                                               staged=bool(run["defer_verification"]), on_progress=progress)
                elif action in {"analyze", "design"}:
                    if action == "design" and previous is None:
                        raise ValueError("Previous requirements are missing")
                    outcome = orchestrator.run(
                        run_id, run["task_text"], sources, directory, confirm_requirements=action == "design",
                        stop_after_compile=bool(run["defer_verification"]), previous_result=previous,
                        on_progress=progress,
                    )
                else:
                    if previous is None:
                        raise ValueError("Missing run checkpoint")
                    outcome = orchestrator.resume(previous, directory, action=action, reply=reply,
                                                  staged=bool(run["defer_verification"]), on_progress=progress)
                check_cancelled()
                write(finish=True, status=outcome.status, owner=None, command_json=None, phase=outcome.pause.role if outcome.pause else "finished",
                                 trace_json=json.dumps([item.model_dump(mode="json")
                                                        for item in outcome.trace], ensure_ascii=False),
                                 result_json=outcome.model_dump_json(), usage_json=outcome.provider_stats.model_dump_json())
                if (action == "analyze" or (action == "clarify" and outcome.pause
                        and outcome.pause.role in {"analyst", "architect"}) or (reply and reply.revised_task)) and outcome.requirements:
                    trace_writer.artifact("analyst", "извлечённые требования", {
                        "requirements": [item.model_dump(mode="json")
                                         for item in outcome.requirements.requirements],
                        "clarifications": [item.model_dump(mode="json")
                                           for item in outcome.requirements.clarifications],
                        "clarification_answers": [item.model_dump(mode="json")
                                                  for item in outcome.requirements.clarification_answers],
                    })
                if action == "design" and outcome.architecture:
                    trace_writer.artifact("architect", "подтверждённый проект DAG", {
                        "decisions": [item.model_dump(mode="json")
                                      for item in outcome.architecture.decisions],
                        "pipeline": outcome.architecture.pipeline.model_dump(mode="json"),
                    })
                if action in {"design", "repair", "clarify"} and outcome.attempts:
                    trace_writer.artifact("developer", "скомпилированный SQL",
                                          outcome.attempts[-1].developer.model_dump(mode="json"))
                if action in {"repair", "clarify", "design"} and any(a.repair for a in outcome.attempts):
                    trace_writer.artifact("verifier", "предложения и итог ремонта", {
                        "proposals": [item.repair.model_dump(mode="json")
                                      for item in outcome.attempts if item.repair],
                        "status": outcome.status,
                        "repair_outcome": outcome.repair_outcome,
                        "report_statuses": [item.report.status for item in outcome.attempts
                                            if item.report],
                    })
            except _Cancelled:
                return
            except Exception as error:
                if store.worker_update(run_id, version, status="failed", phase="failed", owner=None,
                                       error=f"{type(error).__name__}: {error}"[:500]):
                    store.append_activity(run_id, "orchestrator", "operation_failed",
                                          type(error).__name__)
            finally:
                heartbeat_stop.set()
                if heartbeat_thread is not None:
                    heartbeat_thread.join(timeout=1)

        def tracked_worker():
            try:
                worker()
            finally:
                with inflight_lock:
                    inflight_runs[run_id] -= 1
                    if not inflight_runs[run_id]:
                        del inflight_runs[run_id]
        with inflight_lock:
            inflight_runs[run_id] = inflight_runs.get(run_id, 0) + 1
        try:
            executor.submit(tracked_worker)
        except Exception:
            with inflight_lock:
                inflight_runs[run_id] -= 1
                if not inflight_runs[run_id]:
                    del inflight_runs[run_id]
            raise

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/demos/stock")
    def stock_demo():
        """Run the bundled stock fixture; this is a deterministic demo, not an agent run."""
        spec = stock_pipeline()
        report = run_pipeline(spec, EXAMPLES / "stock")
        return {"mode": "deterministic_fixture", "scenario": "stock_ledger",
                "specification": spec.model_dump(mode="json"),
                "report": report.model_dump(mode="json")}

    @app.get("/api/capabilities")
    def capabilities():
        llm_modes = {}
        for choice in ("qwen", "deepseek", "hybrid"):
            try:
                ProviderConfig.from_env(profile=choice)
                llm_modes[choice] = True
            except ValueError:
                llm_modes[choice] = False
        try:
            config = ProviderConfig.from_env()
            provider = config.provider
        except ValueError:
            provider = "invalid_configuration"
        return {
            "provider": provider, "llm_available": provider in {"openai", "openai_compatible", "deepseek"} or any(llm_modes.values()),
            "demo_available": True, "real_available": provider in {"openai", "openai_compatible", "deepseek"} or any(llm_modes.values()),
            "llm_modes": llm_modes,
            "fallback_available": bool(config.fallback) if provider != "invalid_configuration" else False,
            "demo_text": DemoMockProvider.DEMO_TEXT,
            "stock_text": DemoMockProvider.STOCK_TEXT,
            "max_upload_bytes": MAX_SOURCE_BYTES,
            "supported_operations": ["read", "select", "filter", "join", "calculate",
                                     "aggregate", "cast", "compare", "project", "distinct"],
            "postgresql_available": False,
            "airflow_available": bool(os.getenv("PIPEVERIFY_AIRFLOW_TEST_API_URL")),
            "clickhouse_available": False,
        }

    @app.get("/api/dashboard")
    def dashboard():
        projects = store.list_projects()
        runs = [_public_run(item) for item in store.list_runs(limit=8)]
        return {"projects": projects, "recent_runs": runs,
                "project_count": len(projects),
                "run_count": sum(project["run_count"] for project in projects),
                "passed_count": sum(run["status"] == "completed" for run in runs)}

    @app.get("/api/projects")
    def list_projects():
        return store.list_projects()

    @app.post("/api/projects", status_code=201)
    def create_project(payload: ProjectCreate):
        return store.create_project(payload.name)

    @app.get("/api/projects/{project_id}")
    def get_project(project_id: str):
        project_or_404(project_id)
        return next(item for item in store.list_projects() if item["id"] == project_id)

    @app.get("/api/projects/{project_id}/sources")
    def list_sources(project_id: str):
        project_or_404(project_id)
        return store.list_sources(project_id)

    def deletion_preview(project_id, source_id=None):
        try:
            result = preview_deletion(store, project_id, source_id)
            with inflight_lock:
                active = set(inflight_runs)
            if active:
                result["blocked"] |= any(item["id"] in active and (source_id is None or
                    source_id in json.loads(item["source_ids_json"])) for item in store.list_runs(project_id, limit=1000000))
            return result
        except DeletionError as error:
            raise HTTPException(error.status, str(error)) from error

    def perform_deletion(project_id, payload, source_id=None):
        try:
            with inflight_lock:
                active = set(inflight_runs)
            return delete_owned(store, project_id, payload.token, source_id, inflight=active)
        except DeletionError as error:
            raise HTTPException(error.status, str(error)) from error
        except OSError as error:
            raise HTTPException(409, "Не удалось удалить локальные файлы. Закройте использующие их программы и повторите удаление.") from error
        except sqlite3.Error as error:
            raise HTTPException(409, "Не удалось удалить связанные записи. Удаление отменено.") from error

    @app.get("/api/projects/{project_id}/deletion")
    def project_deletion_preview(project_id: str):
        return deletion_preview(project_id)

    @app.delete("/api/projects/{project_id}")
    def delete_project(project_id: str, payload: DeleteConfirmation):
        return perform_deletion(project_id, payload)

    @app.get("/api/projects/{project_id}/sources/{source_id}/deletion")
    def source_deletion_preview(project_id: str, source_id: str):
        return deletion_preview(project_id, source_id)

    @app.delete("/api/projects/{project_id}/sources/{source_id}")
    def delete_source(project_id: str, source_id: str, payload: DeleteConfirmation):
        return perform_deletion(project_id, payload, source_id)

    def add_content(project_id: str, filename: str, content: bytes, *, is_demo: bool):
        project_or_404(project_id)
        try:
            source, count = inspect_csv(filename, content)
        except UploadError as error:
            raise HTTPException(422, str(error)) from error
        if store.get_source(project_id, source.id):
            raise HTTPException(409, "A source with this filename already exists")
        path = store.project_dir(project_id) / source.file
        try:
            with path.open("xb") as handle:
                handle.write(content)
            return store.add_source(project_id, source, count, is_demo)
        except FileExistsError as error:
            raise HTTPException(409, "A source with this filename already exists") from error
        except FileNotFoundError as error:
            raise HTTPException(409, "Проект уже удалён. Обновите список проектов.") from error
        except sqlite3.IntegrityError as error:
            path.unlink(missing_ok=True)
            raise HTTPException(409, "A source with this filename already exists") from error

    @app.put("/api/projects/{project_id}/sources/{filename}", status_code=201)
    async def upload_source(project_id: str, filename: str, request: Request):
        project_or_404(project_id)
        chunks = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_SOURCE_BYTES:
                raise HTTPException(413, "CSV exceeds upload limit")
            chunks.append(chunk)
        if not total:
            raise HTTPException(422, "CSV is empty")
        return add_content(project_id, filename, b"".join(chunks), is_demo=False)

    @app.post("/api/projects/{project_id}/demo-sources", status_code=201)
    def seed_demo(project_id: str):
        project_or_404(project_id)
        if store.list_sources(project_id):
            raise HTTPException(409, "Demo data can be added only to an empty project")
        return [add_content(project_id, source.file, (EXAMPLES / source.file).read_bytes(),
                            is_demo=True)
                for source in demo_pipeline().sources]

    @app.get("/api/projects/{project_id}/db-connections")
    def list_db_connections(project_id: str):
        project_or_404(project_id)
        return [public_connection(item).model_dump(mode="json")
                for item in store.list_data_connections(project_id)]

    @app.post("/api/projects/{project_id}/db-connections", status_code=201)
    def create_db_connection(project_id: str, payload: ConnectionInput):
        project_or_404(project_id)
        values = payload.model_dump()
        values["password"] = payload.password.get_secret_value()
        try:
            make_connector(payload.kind, values).test_connection()
        except ImportError as error:
            raise HTTPException(503, "Install optional database drivers with pip install -e '.[db]'") from error
        except ValueError as error:
            raise HTTPException(503, str(error)) from error
        except Exception as error:
            raise HTTPException(422, f"{payload.kind} connection failed ({type(error).__name__})") from error
        try:
            row = store.create_data_connection(project_id, payload.name, payload.kind, values)
        except sqlite3.IntegrityError as error:
            raise HTTPException(409, "A connection with this name already exists in the project") from error
        except ValueError as error:
            raise HTTPException(503, str(error)) from error
        return public_connection(row).model_dump(mode="json")

    def connector_or_404(project_id: str, connection_id: str):
        try:
            row = store.get_data_connection(project_id, connection_id)
        except Exception as error:
            raise HTTPException(503, "Could not decrypt saved database credentials; check PIPEVERIFY_ENCRYPTION_KEY") from error
        if row is None:
            raise HTTPException(404, "Database connection not found in this project")
        try:
            return row, make_connector(row["kind"], row["config"])
        except ImportError as error:
            raise HTTPException(503, "Install optional database drivers with pip install -e '.[db]'") from error

    def airflow_record_or_404(project_id: str, export_id: str) -> AirflowExportRecord:
        record = airflow_registry.get(export_id)
        if record is None or record.project_id != project_id:
            raise HTTPException(404, "Airflow DAG version not found")
        return record

    def airflow_connection_payload(connection_id: str, config: dict, kind: str) -> dict:
        host = config["host"]
        port = config["port"]
        if kind == "postgresql":
            host = os.getenv("PIPEVERIFY_AIRFLOW_TEST_POSTGRES_HOST", host)
            port = int(os.getenv("PIPEVERIFY_AIRFLOW_TEST_POSTGRES_PORT", port))
        else:
            host = os.getenv("PIPEVERIFY_AIRFLOW_TEST_CLICKHOUSE_HOST", host)
            port = int(os.getenv("PIPEVERIFY_AIRFLOW_TEST_CLICKHOUSE_PORT", port))
        extra = {"secure": bool(config.get("secure", False)),
                 "sslmode": config.get("sslmode", "prefer")}
        return {
            "connection_id": connection_id,
            "conn_type": "postgres" if kind == "postgresql" else "generic",
            "description": "PipeVerify AI generated connection; managed from project credentials",
            "host": host, "login": config["username"],
            "password": config.get("password", ""), "schema": config["database"],
            "port": port,
            "extra": json.dumps(extra, separators=(",", ":")),
        }

    def sync_airflow_connections(record: AirflowExportRecord) -> None:
        client = AirflowApiClient()
        spec = PipelineSpec.model_validate(record.specification)
        for source in spec.sources:
            saved = store.get_data_connection(record.project_id, source.connection_id or "")
            if saved is None or saved["kind"] != "postgresql":
                raise ValueError(f"PostgreSQL connection for source {source.id} is unavailable")
            client.upsert_connection(airflow_connection_payload(
                record.source_connection_ids[source.id], saved["config"], "postgresql"))
        saved_sink = (store.get_data_connection(record.project_id, record.sink_data_connection_id)
                      if record.sink_data_connection_id else None)
        if saved_sink is None or saved_sink["kind"] != "clickhouse":
            raise ValueError("ClickHouse connection is unavailable")
        client.upsert_connection(airflow_connection_payload(
            record.sink_connection_id, saved_sink["config"], "clickhouse"))

    def safe_dag_file(directory_value: str | None, record: AirflowExportRecord,
                      *, source: str | None = None) -> Path:
        if not directory_value:
            raise AirflowUnavailable("Airflow DAG directory is not configured")
        directory = Path(directory_value).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        destination = (directory / f"{record.dag_id}.py").resolve()
        if destination.parent != directory:
            raise AirflowExportError("Generated DAG path escaped the configured directory")
        temp = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory,
                                             prefix=".pipeverify-", suffix=".tmp", delete=False) as handle:
                temp = Path(handle.name)
                handle.write(source if source is not None else record.dag_source)
                handle.flush()
                os.fsync(handle.fileno())
            temp.replace(destination)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        return destination

    def validate_airflow_in_background(export_id: str) -> None:
        record = airflow_registry.get(export_id)
        if record is None:
            return
        try:
            dags_dir = os.getenv("PIPEVERIFY_AIRFLOW_TEST_DAGS_DIR")
            test_dag = AirflowExporter().export(
                PipelineSpec.model_validate(record.specification), version=record.version,
                schedule=None, source_connection_ids=record.source_connection_ids,
                sink_connection_id=record.sink_connection_id,
                project_id=record.project_id, test_mode=True,
            )
            safe_dag_file(dags_dir, record, source=test_dag.source)
            sync_airflow_connections(record)
            AirflowApiClient().wait_for_dag(record.dag_id, timeout_seconds=30)
            airflow_registry.finish_validation(
                export_id, success=True,
                detail="Generated Python imported in the isolated Airflow 3 test environment",
            )
        except Exception as error:
            airflow_registry.finish_validation(
                export_id, success=False, detail=sanitize_error(f"{type(error).__name__}: {error}"),
            )

    def refresh_airflow_test(record: AirflowExportRecord) -> AirflowExportRecord:
        if not record.test or record.test.state.lower() in {"success", "failed", "canceled", "cancelled"}:
            return record
        try:
            client = AirflowApiClient()
            run = client.get_run(record.dag_id, record.test.dag_run_id)
            task_items = client.get_task_instances(record.dag_id, record.test.dag_run_id)
            tasks = [AirflowTaskStatus(
                task_id=str(item.get("task_id", "unknown")),
                state=str(item.get("state") or "none"),
                try_number=item.get("try_number"),
            ) for item in task_items]
            run_state = str(run.get("state") or "queued")
            summary_data = {
                "dag_run_id": record.test.dag_run_id, "state": run_state,
                "tasks": [item.model_dump(mode="json") for item in tasks],
                "updated_at": datetime.now(timezone.utc),
            }
            if run_state.lower() == "success":
                spec = PipelineSpec.model_validate(record.specification)
                task_ids = AirflowExporter().export(
                    spec, version=record.version, schedule=record.schedule,
                    source_connection_ids=record.source_connection_ids,
                    sink_connection_id=record.sink_connection_id, project_id=record.project_id,
                ).task_ids
                final_task = task_ids[spec.result]
                final_value = client.get_xcom_return(record.dag_id, record.test.dag_run_id, final_task)
                if isinstance(final_value, dict):
                    summary_data.update({
                        "verification_status": final_value.get("verification_status"),
                        "clickhouse_status": final_value.get("clickhouse_status"),
                        "output_rows": final_value.get("output_rows"),
                        "checks_passed": final_value.get("checks_passed"),
                    })
                else:
                    summary_data["error"] = "Airflow succeeded but the verification result artifact is missing"
            elif run_state.lower() in {"failed", "canceled", "cancelled"}:
                failed = [item for item in task_items if item.get("state") in {"failed", "upstream_failed"}]
                messages = []
                for item in failed[:3]:
                    task_id = str(item.get("task_id", "unknown"))
                    try:
                        messages.append(client.get_task_log(
                            record.dag_id, record.test.dag_run_id, task_id,
                            int(item.get("try_number") or 1)))
                    except AirflowUnavailable:
                        messages.append(f"{task_id}: {item.get('state')}")
                summary_data["error"] = sanitize_error("\n".join(messages) or "Airflow DAG run failed")
            airflow_registry.update_test(record.id, AirflowTestSummary.model_validate(summary_data))
        except AirflowUnavailable:
            # Temporary polling outages do not convert a running DAG into a failure.
            return record
        return airflow_registry.get(record.id) or record

    @app.get("/api/projects/{project_id}/db-connections/{connection_id}/tables")
    def list_db_tables(project_id: str, connection_id: str,
                       namespace: str | None = None):
        row, connector = connector_or_404(project_id, connection_id)
        try:
            selected_namespace = namespace or ("public" if row["kind"] == "postgresql" else row["config"]["database"])
            names = connector.list_tables(selected_namespace)
            return {"tables": names, "namespace": selected_namespace}
        except Exception as error:
            raise HTTPException(422, f"Could not list tables ({type(error).__name__})") from error

    @app.get("/api/projects/{project_id}/db-connections/{connection_id}/tables/{namespace}/{table}")
    def preview_db_table(project_id: str, connection_id: str, namespace: str, table: str,
                         limit: int = Query(default=20, ge=1, le=100)):
        _, connector = connector_or_404(project_id, connection_id)
        try:
            info = connector.describe_table(namespace, table)
            rows = connector.preview(namespace, table, limit)
            return {"source": info.model_dump(mode="json"),
                    "columns": [item.model_dump(mode="json") for item in info.columns],
                    "rows": rows, "sample_count": len(rows), "limited": True}
        except Exception as error:
            raise HTTPException(422, f"Could not inspect table ({type(error).__name__})") from error

    @app.post("/api/projects/{project_id}/database-demo/revenue")
    def run_database_revenue(project_id: str, payload: DatabaseRevenueRequest):
        _, source_connector = connector_or_404(project_id, payload.postgresql_connection_id)
        _, target_connector = connector_or_404(project_id, payload.clickhouse_connection_id)
        if not isinstance(source_connector, PostgreSQLConnector) or not isinstance(target_connector, ClickHouseConnector):
            raise HTTPException(422, "Select a PostgreSQL source and a ClickHouse destination")
        template = demo_pipeline(include_reference_row_count_contract=False)
        source_rows = {}
        table_sources = []
        try:
            for original in template.sources:
                table = payload.orders_table if original.id == "orders" else payload.items_table
                info = source_connector.describe_table(payload.namespace, table)
                expected = [(column.name, column.type, column.nullable)
                            for column in original.input_schema.columns]
                actual = [(column.name, column.type, column.nullable) for column in info.columns]
                if actual != expected:
                    raise ValueError(f"{table} schema must match the revenue pipeline source columns")
                schema = Schema(columns=[Column(**item.model_dump()) for item in info.columns],
                                grain=original.input_schema.grain)
                table_sources.append(original.model_copy(update={
                    "kind": "table", "file": None,
                    "connection_id": payload.postgresql_connection_id,
                    "namespace": info.namespace, "table": table,
                    "input_schema": schema,
                }))
                source_rows[original.id] = source_connector.read_table(payload.namespace, table)
        except Exception as error:
            raise HTTPException(422, f"Could not read PostgreSQL source ({type(error).__name__}): {error}") from error
        specification = PipelineSpec.model_validate(template.model_dump(mode="python") | {"sources": table_sources})
        report = VerificationEngine().verify(specification, root, source_rows=source_rows)
        expected_rows = paid_revenue_oracle(source_rows,
                                             next(contract.relation for contract in specification.contracts
                                                  if getattr(contract, "rule", None) == "paid_revenue"))
        if not report.passed or report.result != expected_rows:
            return {"status": "verification_failed", "specification": specification.model_dump(mode="json"),
                    "verification": report.model_dump(mode="json"), "expected": expected_rows,
                    "clickhouse": None}
        try:
            saved = target_connector.write_revenue(project_id, expected_rows)
        except Exception as error:
            raise HTTPException(502, f"ClickHouse write/read-back failed ({type(error).__name__})") from error
        return {"status": "verified_and_loaded", "specification": specification.model_dump(mode="json"),
                "verification": report.model_dump(mode="json"), "expected": expected_rows,
                "clickhouse": saved}

    @app.get("/api/projects/{project_id}/airflow/exports")
    def list_airflow_exports(project_id: str):
        project_or_404(project_id)
        return [item.model_dump(mode="json") for item in airflow_registry.list(project_id)]

    @app.post("/api/projects/{project_id}/airflow/exports", status_code=201)
    def create_airflow_export(project_id: str, payload: AirflowExportCreate):
        project_or_404(project_id)
        specification = PipelineSpec.from_json(payload.specification.to_json())
        if not specification.contracts or any(not contract.provenance.confirmed
                                               for contract in specification.contracts):
            raise HTTPException(422, "Airflow export requires independently confirmed contracts")
        source_rows = {}
        for source in specification.sources:
            if source.kind != "table" or not source.connection_id or not source.namespace or not source.table:
                raise HTTPException(422, "Airflow export currently requires PostgreSQL table sources")
            row, connector = connector_or_404(project_id, source.connection_id)
            if row["kind"] != "postgresql" or not isinstance(connector, PostgreSQLConnector):
                raise HTTPException(422, f"Source {source.id} must use a PostgreSQL connection")
            try:
                info = connector.describe_table(source.namespace, source.table)
                expected = [(column.name, column.type, column.nullable)
                            for column in source.input_schema.columns]
                observed = [(column.name, column.type, column.nullable) for column in info.columns]
                if observed != expected:
                    raise ValueError(f"{source.namespace}.{source.table} schema changed")
                source_rows[source.id] = connector.read_table(source.namespace, source.table)
            except Exception as error:
                raise HTTPException(422, f"Could not validate PostgreSQL source {source.id} ({type(error).__name__})") from error
        sink_row = store.get_data_connection(project_id, payload.clickhouse_connection_id)
        if sink_row is None or sink_row["kind"] != "clickhouse":
            raise HTTPException(422, "Select a ClickHouse target connection")
        report = VerificationEngine().verify(specification, store.project_dir(project_id),
                                             source_rows=source_rows)
        if not report.passed:
            failures = [{"id": check.id, "status": check.status, "detail": check.detail}
                        for check in report.checks if check.status not in {"passed", "not_applicable"}]
            raise HTTPException(422, {"message": "Deterministic verification did not pass",
                                      "checks": failures[:20]})
        try:
            version = airflow_registry.next_version(project_id, specification.id)
            export_id = uuid4().hex
            source_connection_ids = {
                source.id: f"pv_{export_id[:12]}_s_{hashlib.sha256(source.id.encode()).hexdigest()[:10]}"
                for source in specification.sources
            }
            sink_connection_id = f"pv_{export_id[:12]}_clickhouse"
            artifact = AirflowExporter().export(
                specification, version=version, schedule=payload.schedule,
                source_connection_ids=source_connection_ids,
                sink_connection_id=sink_connection_id, project_id=project_id,
            )
            record = airflow_registry.create(
                export_id=export_id, project_id=project_id, pipeline_id=specification.id,
                version=version, dag_id=artifact.dag_id, schedule=payload.schedule,
                specification=specification.model_dump(mode="json"), source_code=artifact.source,
                source_connection_ids=source_connection_ids,
                sink_connection_id=sink_connection_id,
                sink_data_connection_id=payload.clickhouse_connection_id,
            )
        except AirflowExportError as error:
            raise HTTPException(422, str(error)) from error
        except Exception as error:
            raise HTTPException(409, f"Could not save DAG version ({type(error).__name__})") from error
        return record.model_dump(mode="json")

    @app.get("/api/projects/{project_id}/airflow/exports/{export_id}")
    def get_airflow_export(project_id: str, export_id: str):
        record = airflow_record_or_404(project_id, export_id)
        record = refresh_airflow_test(record)
        return record.model_dump(mode="json")

    @app.get("/api/projects/{project_id}/airflow/exports/{export_id}/dag.py")
    def download_airflow_dag(project_id: str, export_id: str):
        record = airflow_record_or_404(project_id, export_id)
        return Response(record.dag_source, media_type="text/x-python; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{record.dag_id}.py"'})

    @app.post("/api/projects/{project_id}/airflow/exports/{export_id}/validate", status_code=202)
    def validate_airflow_export(project_id: str, export_id: str):
        record = airflow_record_or_404(project_id, export_id)
        client = AirflowApiClient()
        if not client.configured:
            raise HTTPException(503, "Configure the isolated Airflow test API and DAG folder first")
        try:
            airflow_registry.start_validation(export_id)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        executor.submit(validate_airflow_in_background, export_id)
        return airflow_registry.get(record.id).model_dump(mode="json")

    @app.post("/api/projects/{project_id}/airflow/exports/{export_id}/test", status_code=202)
    def test_airflow_export(project_id: str, export_id: str):
        record = airflow_record_or_404(project_id, export_id)
        if record.state != AirflowState.VALIDATED:
            raise HTTPException(409, "DAG must be imported and validated in the Airflow test environment first")
        client = AirflowApiClient()
        if not client.configured:
            raise HTTPException(503, "Airflow test API is not configured")
        run_id = f"manual__pipeverify_{uuid4().hex}"
        try:
            airflow_registry.start_test(export_id, run_id)
            client.trigger_dag(record.dag_id, run_id)
        except (ValueError, AirflowUnavailable) as error:
            failed = AirflowTestSummary(dag_run_id=run_id, state="failed",
                                        error=sanitize_error(str(error)),
                                        updated_at=datetime.now(timezone.utc))
            try:
                airflow_registry.update_test(export_id, failed)
            except Exception:
                pass
            raise HTTPException(503 if isinstance(error, AirflowUnavailable) else 409,
                                sanitize_error(str(error))) from error
        return airflow_registry.get(export_id).model_dump(mode="json")

    @app.post("/api/projects/{project_id}/airflow/exports/{export_id}/approve")
    def approve_airflow_export(project_id: str, export_id: str, payload: AirflowConfirmation):
        airflow_record_or_404(project_id, export_id)
        if not payload.confirmed:
            raise HTTPException(400, "Explicit confirmation is required")
        try:
            airflow_registry.approve(export_id)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return airflow_registry.get(export_id).model_dump(mode="json")

    @app.post("/api/projects/{project_id}/airflow/exports/{export_id}/publish")
    def publish_airflow_export(project_id: str, export_id: str, payload: AirflowConfirmation):
        record = airflow_record_or_404(project_id, export_id)
        if not payload.confirmed:
            raise HTTPException(400, "Explicit confirmation is required before publication")
        if record.state != AirflowState.APPROVED or not record.approval_confirmed or record.test_status != "passed":
            raise HTTPException(409, "Only a successfully tested and explicitly approved DAG can be published")
        deploy_root_value = os.getenv("PIPEVERIFY_AIRFLOW_PUBLISH_DAGS_DIR")
        if not deploy_root_value:
            raise HTTPException(503, "Configure a dedicated Airflow publication DAG directory")
        deploy_root = Path(deploy_root_value).expanduser().resolve()
        test_root_value = os.getenv("PIPEVERIFY_AIRFLOW_TEST_DAGS_DIR")
        if test_root_value:
            test_root = Path(test_root_value).expanduser().resolve()
            if deploy_root == test_root or deploy_root in test_root.parents or test_root in deploy_root.parents:
                raise HTTPException(422, "Test and publication DAG directories must be separate")
        try:
            destination = safe_dag_file(str(deploy_root), record)
            airflow_registry.deploy(export_id, str(destination))
        except (ValueError, AirflowExportError) as error:
            raise HTTPException(409, str(error)) from error
        return airflow_registry.get(export_id).model_dump(mode="json")

    @app.get("/api/projects/{project_id}/sources/{source_id}/preview")
    def preview_source(project_id: str, source_id: str,
                       limit: int = Query(default=20, ge=1, le=100)):
        project_or_404(project_id)
        item = store.get_source(project_id, source_id)
        if item is None:
            raise HTTPException(404, "Source not found")
        source = Source.model_validate(item["source"])
        try:
            rows = read_source(source, store.project_dir(project_id))
        except InputError as error:
            raise HTTPException(422, str(error)) from error
        return {"source": item, "columns": source.input_schema.model_dump(mode="json")["columns"],
                "rows": _display_value(rows[:limit]), "total_rows": len(rows)}

    @app.get("/api/projects/{project_id}/runs")
    def list_project_runs(project_id: str):
        project_or_404(project_id)
        return [_public_run(item) for item in store.list_runs(project_id)]

    @app.post("/api/projects/{project_id}/runs", status_code=202)
    def start_run(project_id: str, payload: RunCreate):
        project_or_404(project_id)
        if len(payload.source_ids) != len(set(payload.source_ids)):
            raise HTTPException(422, "Select each source once")
        source_items = [store.get_source(project_id, source_id) for source_id in payload.source_ids]
        if any(item is None for item in source_items):
            raise HTTPException(422, "Selected source does not exist in this project")
        sources = _ordered_sources(source_items)
        for source in sources:
            try:
                read_source(source, store.project_dir(project_id))
            except InputError as error:
                raise HTTPException(422, str(error)) from error
        try:
            if payload.llm_mode and payload.provider_mode == "mock":
                raise HTTPException(422, "LLM model selection requires real mode")
            if payload.provider_mode == "mock":
                config = ProviderConfig(provider="mock", model="teaching-mock-v1")
            elif payload.llm_mode:
                config = ProviderConfig.from_env(profile=payload.llm_mode)
            else:
                config = ProviderConfig.from_env()
        except ValueError as error:
            raise HTTPException(503, "LLM provider configuration is invalid") from error
        if payload.provider_mode == "real" and config.provider == "mock":
            raise HTTPException(503, "Real LLM is not configured")
        if config.provider == "mock":
            revenue = (payload.task_text in {DemoMockProvider.DEMO_TEXT,
                                             DemoMockProvider.AMBIGUOUS_TEXT}
                       and sources == demo_pipeline().sources)
            stock = (payload.task_text == DemoMockProvider.STOCK_TEXT
                     and sources == stock_pipeline().sources)
            if not (revenue or stock):
                raise HTTPException(422, "Mock mode supports the documented revenue or stock task with matching source schemas. Configure a real LLM for other tasks.")
            if (payload.demo_fault in {"missing_filter"} and not revenue
                    or payload.demo_fault in {"wrong_sign", "wrong_grouping", "missing_category"}
                    and not stock):
                raise HTTPException(422, "Selected teaching fault does not match the task")
        elif payload.demo_fault:
            raise HTTPException(422, "Fault injection is available only in mock mode")
        mode = ("demo_fixture" if all(item["is_demo"] for item in source_items)
                else "mock_uploaded") if config.provider == "mock" else "llm"
        try:
            record = store.create_run(project_id, payload.task_text, payload.source_ids,
                                  mode, payload.demo_fault, payload.max_repair_attempts,
                                  payload.defer_verification, llm_mode=payload.llm_mode,
                                  limits=config.budget_settings() if payload.llm_mode else None, require_sources=True)
        except (ValueError, sqlite3.IntegrityError) as error:
            raise HTTPException(409, "Проект или выбранный источник уже изменён. Обновите список файлов.") from error
        store.append_activity(record["id"], "orchestrator", "queued", "analyze")
        submit(record["id"], record["run_version"])
        return _public_run(record)

    @app.post("/api/runs/{run_id}/confirm", status_code=202)
    def confirm_run(run_id: str, payload: ContractDecision, expected: int = Header(ge=0, alias="X-Run-Version")):
        run = run_or_404(run_id)
        if run["status"] != "awaiting_confirmation":
            raise HTTPException(409, "Run is not awaiting requirement confirmation")
        pending = OrchestrationResult.model_validate_json(run["result_json"])
        if pending.requirements is None:
            raise HTTPException(409, "Требования недоступны")
        try:
            review = decide_review(pending.requirements, payload)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        updated = pending.model_copy(update={"contract_review": review})
        version = claim(run, "design", "architect", expected, result=updated.model_dump_json())
        store.append_activity(run_id, "orchestrator", "contract_confirmed" if payload.accept else "contract_declined",
                              review.revision)
        store.append_activity(run_id, "orchestrator", "requirements_confirmed",
                              "User confirmed extracted requirements")
        submit(run_id, version)
        return _public_run(run_or_404(run_id))

    @app.post("/api/runs/{run_id}/clarify", status_code=202)
    def clarify_run(run_id: str, payload: ClarificationReply | LegacyAnalystAnswer, expected: int = Header(ge=0, alias="X-Run-Version")):
        run = run_or_404(run_id)
        if run["status"] not in {"needs_clarification", "verification_incomplete"}:
            raise HTTPException(409, "Run is not awaiting clarification")
        previous = OrchestrationResult.model_validate_json(run["result_json"])
        pause = previous.pause or run_pause(previous)
        if isinstance(payload, LegacyAnalystAnswer):
            if not pause or pause.role != "analyst" or previous.exchanges:
                raise HTTPException(409, "Укажите конкретную паузу и ответ для запросившего агента.")
            payload = ClarificationReply(pause_id=pause.id, revised_task=payload.task_text)
        try:
            pause = validate_reply(previous, payload)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        revised = payload.revised_task.strip() if payload.revised_task else None
        if revised and run["mode"] in {"demo_fixture", "mock_uploaded"} and revised not in {
                DemoMockProvider.DEMO_TEXT, DemoMockProvider.STOCK_TEXT}:
            raise HTTPException(422, "Mock mode needs a complete supported task statement")
        role = "analyst" if revised else pause.role
        version = claim(run, "clarify", role, expected, task=revised or run["task_text"],
                        command={"action": "clarify", "reply": payload.model_dump(mode="json")})
        store.append_activity(run_id, role, "clarification_submitted", pause.id)
        submit(run_id, version)
        return _public_run(run_or_404(run_id))

    @app.post("/api/runs/{run_id}/verify", status_code=202)
    def verify_run(run_id: str, expected: int = Header(ge=0, alias="X-Run-Version")):
        run = run_or_404(run_id)
        retry_binding = (run["status"] == "verification_incomplete" and run["result_json"]
                         and can_retry_binding(OrchestrationResult.model_validate_json(run["result_json"])))
        if run["status"] != "ready_for_verification" and not retry_binding:
            raise HTTPException(409, "Run is not ready for verification")
        version = claim(run, "verify", "verification", expected)
        store.append_activity(run_id, "orchestrator", "verification_requested")
        submit(run_id, version)
        return _public_run(run_or_404(run_id))

    @app.post("/api/runs/{run_id}/repair", status_code=202)
    def repair_run(run_id: str, expected: int = Header(ge=0, alias="X-Run-Version")):
        run = run_or_404(run_id)
        if run["status"] != "verification_failed":
            raise HTTPException(409, "A detected violation is required before repair")
        version = claim(run, "repair", "verifier", expected)
        store.append_activity(run_id, "orchestrator", "repair_requested")
        submit(run_id, version)
        return _public_run(run_or_404(run_id))

    @app.post("/api/runs/{run_id}/resume", status_code=202)
    def resume_interrupted(run_id: str, expected: int = Header(ge=0, alias="X-Run-Version")):
        run = run_or_404(run_id)
        if run["phase"] != "interrupted" or not run["command_json"] or run["status"] != "failed":
            raise HTTPException(409, "Нет прерванной операции для продолжения")
        command = json.loads(run["command_json"])
        version = claim(run, "resume", "resuming", expected, command=command)
        submit(run_id, version)
        return _public_run(run_or_404(run_id))

    @app.post("/api/runs/{run_id}/cancel")
    def cancel_run(run_id: str, expected: int = Header(ge=0, alias="X-Run-Version")):
        run = run_or_404(run_id)
        if run["status"] not in {"queued", "running"}:
            raise HTTPException(409, "Only a queued or running operation can be cancelled")
        claim(run, "cancel", "cancelled", expected)
        store.append_activity(run_id, "orchestrator", "operation_cancelled",
                              "User cancelled the operation")
        return _public_run(run_or_404(run_id))

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str):
        return _public_run(run_or_404(run_id))

    @app.get("/api/runs/{run_id}/activity")
    def get_run_activity(run_id: str):
        run_or_404(run_id)
        return store.list_activity(run_id)

    @app.get("/api/runs/{run_id}/llm-calls")
    def get_llm_calls(run_id: str):
        from .llm_calls import read_calls
        run = run_or_404(run_id)
        return read_calls(store.root, run_id, active=run["status"] in {"queued", "running"})

    @app.get("/api/runs/{run_id}/detail")
    def get_run_detail(run_id: str):
        result = run_result_or_404(run_id)
        if "pause" not in result:
            legacy_pause = run_pause(OrchestrationResult.model_validate(result))
            result["pause"] = legacy_pause.model_dump(mode="json") if legacy_pause else None
        return result

    @app.get("/api/runs/{run_id}/spec")
    def get_run_spec(run_id: str):
        result = run_result_or_404(run_id)
        versions = result["versions"]
        if not versions:
            raise HTTPException(404, "Pipeline specification is not available yet")
        return versions[-1]["specification"]

    @app.get("/api/runs/{run_id}/report")
    def get_run_report(run_id: str):
        result = run_result_or_404(run_id)
        attempts = result["attempts"]
        if not attempts or not attempts[-1]["report"]:
            raise HTTPException(404, "Verification report is not available yet")
        return attempts[-1]["report"]

    @app.get("/api/runs/{run_id}/result")
    def get_run_result(run_id: str):
        report = get_run_report(run_id)
        return {"status": report["status"], "rows": report["result"]}

    @app.get("/api/runs/{run_id}/sql")
    def get_run_sql(run_id: str):
        result = run_result_or_404(run_id)
        attempts = result["attempts"]
        if not attempts or not attempts[-1]["developer"]["sql"]:
            raise HTTPException(404, "SQL is not available yet")
        return {"sql": attempts[-1]["developer"]["sql"],
                "stage_sql": attempts[-1]["developer"]["stage_sql"]}

    @app.get("/api/runs/{run_id}/artifact")
    def download_artifact(run_id: str):
        run = run_or_404(run_id)
        if not run["result_json"]:
            raise HTTPException(404, "Artifact is not available yet")
        return Response(run["result_json"], media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="pipeverify-{run_id}.json"'})

    @app.get("/api/runs/{run_id}/spec.json")
    def download_spec(run_id: str):
        spec = get_run_spec(run_id)
        return Response(json.dumps(spec, ensure_ascii=False, indent=2),
                        media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{run_id}-spec.json"'})

    @app.get("/api/runs/{run_id}/report.json")
    def download_report(run_id: str):
        report = get_run_report(run_id)
        return Response(json.dumps(report, ensure_ascii=False, indent=2),
                        media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{run_id}-report.json"'})

    @app.get("/api/runs/{run_id}/pipeline.sql")
    def download_sql(run_id: str):
        sql = get_run_sql(run_id)["sql"]
        return Response(sql + "\n", media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{run_id}.sql"'})

    @app.get("/api/runs/{run_id}/result.csv")
    def download_result_csv(run_id: str):
        report = get_run_report(run_id)
        spec = get_run_spec(run_id)
        columns = [item["name"] for item in spec["target"]["output_schema"]["columns"]]
        handle = StringIO(newline="")
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(report["result"])
        return Response("\ufeff" + handle.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{run_id}-result.csv"'})

    return app


app = create_app()
