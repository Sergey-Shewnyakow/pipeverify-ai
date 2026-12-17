"""Deletion removes only confirmed owned data and rolls back failed moves/SQL."""
import json
from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from webapi.app import create_app, EXAMPLES
from webapi.deletion import DeletionError, delete_owned, preview_deletion


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda **kwargs: False)
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("LLM_FALLBACK_ENABLED", "false")
    app = create_app(tmp_path)
    with TestClient(app) as client:
        project = client.post("/api/projects", json={"name": "Delete test"}).json()["id"]
        client.post(f"/api/projects/{project}/demo-sources")
        yield client, app.state.store, project


def saved_run(store, project, sources):
    run = store.create_run(project, "Test", sources, "mock_uploaded", None, 0, require_sources=True)
    store.update_run(run["id"], status="completed", phase="finished")
    store.append_activity(run["id"], "orchestrator", "completed")
    trace = store.root / "agent_traces" / run["id"]
    trace.mkdir(parents=True, exist_ok=True)
    (trace / "report.txt").write_text("saved", encoding="utf-8")
    return run["id"]


def remove(client, path):
    preview = client.get(path + "/deletion")
    assert preview.status_code == 200
    return client.request("DELETE", path, json={"token": preview.json()["token"]})


def test_delete_unused_source_and_upload_same_name_again(workspace):
    client, store, project = workspace
    original = (EXAMPLES / "orders.csv").read_bytes()
    path = f"/api/projects/{project}/sources/orders"
    assert client.request("DELETE", path).status_code == 422
    result = remove(client, path)
    assert result.status_code == 200 and result.json()["deleted_run_ids"] == []
    assert not (store.project_dir(project) / "orders.csv").exists()
    assert (store.project_dir(project) / "order_items.csv").exists()
    assert client.get(path + "/preview").status_code == 404
    assert [row["id"] for row in client.get(f"/api/projects/{project}/sources").json()] == ["order_items"]
    assert client.put(f"/api/projects/{project}/sources/orders.csv", content=original).status_code == 201
    assert (EXAMPLES / "orders.csv").read_bytes() == original


def test_source_deletion_removes_affected_runs_only_and_cleans_logs(workspace):
    client, store, project = workspace
    affected = saved_run(store, project, ["orders", "order_items"])
    unaffected = saved_run(store, project, ["order_items"])
    preview = client.get(f"/api/projects/{project}/sources/orders/deletion").json()
    assert preview["run_count"] == 1 and not preview["blocked"]
    result = remove(client, f"/api/projects/{project}/sources/orders")
    assert result.json()["deleted_run_ids"] == [affected]
    assert store.get_run(affected) is None and store.get_run(unaffected)
    assert not (store.root / "agent_traces" / affected).exists()
    assert (store.root / "agent_traces" / unaffected / "report.txt").exists()
    with store.connection() as con:
        assert con.execute("SELECT count(*) FROM run_activity WHERE run_id=?", (affected,)).fetchone()[0] == 0
        assert not con.execute("PRAGMA foreign_key_check").fetchall()
    with pytest.raises(ValueError):
        store.create_run(project, "stale source selection", ["orders"], "llm", None, 0, require_sources=True)


def test_project_deletion_removes_local_rows_and_files_but_keeps_other_project(workspace):
    client, store, project = workspace
    run = saved_run(store, project, ["orders"])
    other = client.post("/api/projects", json={"name": "Keep project"}).json()["id"]
    client.post(f"/api/projects/{other}/demo-sources")
    with store.connection() as con:
        con.execute("INSERT INTO data_connections VALUES (?,?,?,?,?,?,?)", ("db_test", project, "local", "postgresql", "{}", "secret_cipher", "now"))
    response = remove(client, f"/api/projects/{project}")
    assert response.status_code == 200 and not response.json()["cleanup_pending"]
    assert client.get(f"/api/projects/{project}").status_code == 404
    assert client.get(f"/api/runs/{run}").status_code == 404
    assert not store.project_dir(project).exists()
    assert (store.project_dir(other) / "orders.csv").exists()
    assert client.get("/api/dashboard").json()["projects"][0]["id"] == other
    with store.connection() as con:
        assert not con.execute("PRAGMA foreign_key_check").fetchall()
        assert con.execute("SELECT count(*) FROM data_connections WHERE project_id=?", (project,)).fetchone()[0] == 0


def test_stale_preview_and_active_runs_are_rejected_without_removing_anything(workspace):
    client, store, project = workspace
    path = f"/api/projects/{project}/sources/orders"
    old = client.get(path + "/deletion").json()
    run = saved_run(store, project, ["orders"])
    assert client.request("DELETE", path, json={"token": old["token"]}).status_code == 409
    store.update_run(run, status="running")
    assert client.get(path + "/deletion").json()["blocked"]
    assert remove(client, path).status_code == 409
    assert remove(client, f"/api/projects/{project}").status_code == 409
    assert (store.project_dir(project) / "orders.csv").exists()
    store.update_run(run, status="cancelled")
    plan = preview_deletion(store, project, "orders")
    with pytest.raises(DeletionError):
        delete_owned(store, project, plan["token"], "orders", inflight=[run])


def test_unknown_ids_cannot_delete_another_projects_source(workspace):
    client, store, project = workspace
    other = client.post("/api/projects", json={"name": "Empty project"}).json()["id"]
    assert client.get(f"/api/projects/{other}/sources/orders/deletion").status_code == 404
    assert client.request("DELETE", f"/api/projects/{other}/sources/orders", json={"token": "0" * 64}).status_code == 404
    assert client.get("/api/projects/unknown/deletion").status_code == 404
    assert (store.project_dir(project) / "orders.csv").exists()


def test_failed_sql_deletion_restores_moved_files_and_records(workspace):
    _, store, project = workspace
    run = saved_run(store, project, ["orders"])
    plan = preview_deletion(store, project)
    with store.connection() as con:
        con.execute("CREATE TRIGGER block_delete BEFORE DELETE ON sources BEGIN SELECT RAISE(ABORT, 'test rollback'); END")
    with pytest.raises(sqlite3.IntegrityError):
        delete_owned(store, project, plan["token"])
    assert store.get_project(project) and store.get_run(run)
    assert (store.project_dir(project) / "orders.csv").exists()
    assert (store.root / "agent_traces" / run / "report.txt").read_text() == "saved"


def test_escaped_source_path_is_rejected_before_deleting_records(workspace):
    _, store, project = workspace
    outside = store.root / "outside.csv"
    outside.write_text("keep", encoding="utf-8")
    with store.connection() as con:
        con.execute("UPDATE sources SET file='../../outside.csv' WHERE project_id=? AND id='orders'", (project,))
    plan = preview_deletion(store, project, "orders")
    with pytest.raises(DeletionError):
        delete_owned(store, project, plan["token"], "orders")
    assert outside.read_text() == "keep" and store.get_source(project, "orders")


def test_failed_file_move_restores_already_staged_project(workspace, monkeypatch):
    _, store, project = workspace
    run = saved_run(store, project, ["orders"])
    plan = preview_deletion(store, project)
    rename = Path.rename
    trace = store.root / "agent_traces" / run
    def fail_trace(self, target):
        if self == trace:
            raise PermissionError("test file lock")
        return rename(self, target)
    monkeypatch.setattr(Path, "rename", fail_trace)
    with pytest.raises(PermissionError):
        delete_owned(store, project, plan["token"])
    assert store.get_run(run) and store.get_project(project)
    assert (store.project_dir(project) / "orders.csv").exists()


def test_airflow_records_are_removed_but_external_deployment_is_preserved(workspace):
    from airflow_adapter.registry import AirflowRegistry
    from backend.demo import demo_pipeline
    client, store, project = workspace
    registry = AirflowRegistry(store.db)
    registry.create(export_id="export_test", project_id=project, pipeline_id="test", version=1,
        dag_id="test_dag", schedule=None, specification=demo_pipeline().model_dump(mode="json"),
        source_code="# test", source_connection_ids={}, sink_connection_id="sink")
    outside = store.root / "deployed.py"
    outside.write_text("# preserve", encoding="utf-8")
    with store.connection() as con:
        con.execute("UPDATE airflow_dag_versions SET deployed_path=?,validation_status='queued' WHERE id='export_test'", (str(outside),))
    assert remove(client, f"/api/projects/{project}").status_code == 409
    with store.connection() as con:
        con.execute("UPDATE airflow_dag_versions SET validation_status='passed' WHERE id='export_test'")
    assert remove(client, f"/api/projects/{project}").status_code == 200
    assert registry.get("export_test") is None and outside.read_text() == "# preserve"


def test_cancelled_but_still_running_model_call_blocks_deletion(workspace, monkeypatch):
    from threading import Event
    import time
    from agents.provider import DemoMockProvider
    client, _, project = workspace
    entered, release = Event(), Event()
    actual = DemoMockProvider.complete
    def blocked(self, request, config):
        entered.set()
        assert release.wait(15)
        return actual(self, request, config)
    monkeypatch.setattr(DemoMockProvider, "complete", blocked)
    try:
        run = client.post(f"/api/projects/{project}/runs", json={"task_text": DemoMockProvider.DEMO_TEXT,
            "source_ids": ["orders", "order_items"], "provider_mode": "mock"}).json()
        assert entered.wait(10)
        current = client.get(f"/api/runs/{run['id']}").json()
        assert client.post(f"/api/runs/{run['id']}/cancel", headers={"X-Run-Version": str(current["run_version"])}).status_code == 200
        path = f"/api/projects/{project}"
        assert client.get(path + "/deletion").json()["blocked"]
        assert remove(client, path).status_code == 409
        release.set()
        for _ in range(100):
            if not client.get(path + "/deletion").json()["blocked"]:
                break
            time.sleep(.05)
        assert remove(client, path).status_code == 200
    finally:
        release.set()
