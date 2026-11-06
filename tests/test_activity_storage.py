"""Persistent agent activity and worker leases do not invalidate active runs."""

from datetime import datetime, timedelta, timezone

from webapi.storage import Store


def test_second_process_does_not_interrupt_recent_run(tmp_path) -> None:
    first = Store(tmp_path)
    project = first.create_project("Agent activity")
    run = first.create_run(project["id"], "example", ["orders"], "llm", None, 3)
    first.update_run(run["id"], status="running", phase="architect")
    first.append_activity(run["id"], "architect", "model_call_started",
                          "Model request started", model="local-model")

    second = Store(tmp_path)
    assert second.get_run(run["id"])["status"] == "running"
    assert second.list_activity(run["id"])[0]["model"] == "local-model"

    old = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    with second.connection() as con:
        con.execute("UPDATE runs SET updated_at=? WHERE id=?", (old, run["id"]))
    second.recover_stale_runs()
    assert second.get_run(run["id"])["status"] == "failed"
    assert second.list_activity(run["id"])[-1]["event"] == "operation_interrupted"


def test_heartbeat_keeps_run_active(tmp_path) -> None:
    store = Store(tmp_path)
    project = store.create_project("Heartbeat")
    run = store.create_run(project["id"], "example", ["orders"], "llm", None, 3)
    store.update_run(run["id"], status="running")
    old = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    with store.connection() as con:
        con.execute("UPDATE runs SET updated_at=? WHERE id=?", (old, run["id"]))
    store.touch_run(run["id"])
    Store(tmp_path).recover_stale_runs()
    assert store.get_run(run["id"])["status"] == "running"
