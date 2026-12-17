"""Exercise concurrent commands, fenced workers and report/budget recovery via HTTP."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

from fastapi.testclient import TestClient

from agents.developer import PipelineDeveloper
from agents.provider import DemoMockProvider, ProviderConfig
from tests.test_web_flow import wait_status
from webapi.app import create_app


def pending_run(client, *, staged=True):
    project = client.post("/api/projects", json={"name": "Checkpoint test"}).json()["id"]
    client.post(f"/api/projects/{project}/demo-sources")
    run = client.post(f"/api/projects/{project}/runs", json={
        "source_ids": ["orders", "order_items"], "task_text": DemoMockProvider.DEMO_TEXT,
        "demo_fault": "missing_filter", "provider_mode": "mock", "defer_verification": staged,
    }).json()
    return project, wait_status(client, run["id"], {"awaiting_confirmation"})


def confirm(client, run):
    return client.post(f"/api/runs/{run['id']}/confirm", headers={"X-Run-Version": str(run["run_version"])},
                       json={"revision": run["contract_review"]["revision"], "accept": True})


def test_simultaneous_confirm_and_stale_version(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        _, pending = pending_run(client)
        barrier = Barrier(2)
        def send(_):
            barrier.wait(timeout=5)
            return confirm(client, pending).status_code
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(send, range(2))) == [202, 409]
        ready = wait_status(client, pending["id"], {"ready_for_verification"})
        path = f"/api/runs/{pending['id']}"
        assert client.post(path + "/verify", headers={"X-Run-Version": str(pending["run_version"])}).status_code == 409
        assert client.post(path + "/verify").status_code == 422
        detail = client.get(path + "/detail").json()
        assert [c["agent"] for c in detail["provider_stats"]["calls"]].count("architect") == 1
        assert ready["remaining_budget"]["requests"] == 10


def test_changed_csv_retains_old_evidence_and_rechecks(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        pid, run = pending_run(client)
        path = f"/api/runs/{run['id']}"
        confirm(client, run)
        wait_status(client, run["id"], {"ready_for_verification"})
        client.post(path + "/verify", headers={"X-Run-Version": str(client.get(path).json()["run_version"])})
        wait_status(client, run["id"], {"verification_failed"})
        old = client.get(path + "/detail").json()["attempts"][0]
        assert old["fingerprint"]
        source = tmp_path / "projects" / pid / "orders.csv"
        source.write_bytes(source.read_bytes().replace(b"cancelled", b"paid"))
        client.post(path + "/repair", headers={"X-Run-Version": str(client.get(path).json()["run_version"])})
        done = wait_status(client, run["id"], {"completed", "failed", "repair_refused"})
        assert done["status"] == "completed"
        attempt = client.get(path + "/detail").json()["attempts"][0]
        assert attempt["fingerprint"] != old["fingerprint"]
        assert attempt["earlier_reports"] == [{"report": old["report"], "fingerprint": old["fingerprint"]}]


def test_restart_after_proposal_applies_saved_patch_without_second_model_call(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    original = PipelineDeveloper.repair
    def block_first(self, *args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(45)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(PipelineDeveloper, "repair", block_first)
    try:
        with TestClient(create_app(tmp_path)) as client:
            _, run = pending_run(client, staged=False)
            path = f"/api/runs/{run['id']}"
            confirm(client, run)
            assert entered.wait(25)
            original_report = client.get(path + "/report").json()
        with TestClient(create_app(tmp_path)) as client:
            interrupted = client.get(path).json()
            assert interrupted["can_resume"] and interrupted["remaining_budget"]["requests"] == 9
            assert client.post(path + "/resume", headers={"X-Run-Version": str(interrupted["run_version"])}).status_code == 202
            done = wait_status(client, run["id"], {"completed", "failed"})
            assert done["status"] == "completed" and done["remaining_budget"]["repairs"] == 2
            release.set()
            detail = client.get(path + "/detail").json()
            assert detail["attempts"][0]["report"] == original_report
            assert [a["report"]["status"] for a in detail["attempts"]] == ["violation", "passed"]
            assert [c["agent"] for c in detail["provider_stats"]["calls"]] == ["analyst", "architect", "verifier"]
    finally:
        release.set()


def test_resume_keeps_spent_call_budget(tmp_path, monkeypatch):
    from importlib import import_module
    api_module = import_module("webapi.app")
    monkeypatch.setattr(api_module, "_config_for", lambda _: ProviderConfig(provider="mock", model="bounded", max_requests=2))
    with TestClient(create_app(tmp_path)) as client:
        _, run = pending_run(client)
        path = f"/api/runs/{run['id']}"
        confirm(client, run)
        wait_status(client, run["id"], {"ready_for_verification"})
        client.post(path + "/verify", headers={"X-Run-Version": str(client.get(path).json()["run_version"])})
        failed = wait_status(client, run["id"], {"verification_failed"})
        assert failed["remaining_budget"]["requests"] == 0
        client.post(path + "/repair", headers={"X-Run-Version": str(client.get(path).json()["run_version"])})
        limited = wait_status(client, run["id"], {"failed"})
        assert limited["errors"][0]["code"] == "request_limit"
        assert limited["remaining_budget"]["requests"] == 0
        assert client.get(path + "/report").json()["status"] == "violation"

def test_cancel_after_provider_start_event_prevents_transport(tmp_path, monkeypatch):
    from webapi.storage import Store
    entered, release, done = Event(), Event(), Event()
    actual_calls = []
    original_log, original_transport = Store.append_activity, DemoMockProvider.complete

    def log(self, run_id, agent, event, *args, **kwargs):
        entry = original_log(self, run_id, agent, event, *args, **kwargs)
        if agent == "architect" and event == "model_call_started":
            entered.set()
            release.wait(20)
        return entry

    def transport(self, request, config):
        actual_calls.append(request.agent)
        return original_transport(self, request, config)

    monkeypatch.setattr(Store, "append_activity", log)
    monkeypatch.setattr(DemoMockProvider, "complete", transport)
    from agents.workflow import AgentWorkflow
    original_design = AgentWorkflow.design
    def design(self, *args, **kwargs):
        try:
            return original_design(self, *args, **kwargs)
        finally:
            done.set()
    monkeypatch.setattr(AgentWorkflow, "design", design)
    try:
        with TestClient(create_app(tmp_path)) as client:
            _, run = pending_run(client)
            path = f"/api/runs/{run['id']}"
            confirm(client, run)
            assert entered.wait(10)
            version = client.get(path).json()["run_version"]
            assert client.post(path + "/cancel", headers={"X-Run-Version": str(version)}).status_code == 200
            release.set()
            assert done.wait(10)
            assert client.get(path).json()["status"] == "cancelled"
            assert actual_calls == ["analyst"]
    finally:
        release.set()

def test_cli_resumes_committed_proposal_without_repeating_verifier(tmp_path, monkeypatch):
    import json
    import sys
    import pytest
    from agents.cycle_cli import main

    output = tmp_path / "run.json"
    base = ["pipeverify", "--output", str(output)]
    monkeypatch.setenv("LLM_FALLBACK_ENABLED", "false")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setattr(sys, "argv", base)
    assert main() == 0
    review = json.loads(output.read_text(encoding="utf8"))["contract_review"]["revision"]
    original = PipelineDeveloper.repair
    def interrupt(self, *args):
        raise KeyboardInterrupt()
    monkeypatch.setattr(PipelineDeveloper, "repair", interrupt)
    monkeypatch.setattr(sys, "argv", base + ["--confirm", "--contract-revision", review,
                                           "--inject-fault", "missing_filter", "--max-repair-attempts", "1"])
    with pytest.raises(KeyboardInterrupt):
        main()
    monkeypatch.setattr(PipelineDeveloper, "repair", original)
    monkeypatch.setattr(sys, "argv", base + ["--resume"])
    assert main() == 0
    result = json.loads(output.read_text(encoding="utf8"))
    assert result["status"] == "completed" and result["remaining_repairs"] == 0
    assert [a["report"]["status"] for a in result["attempts"]] == ["violation", "passed"]
    assert [c["agent"] for c in result["provider_stats"]["calls"]] == ["analyst", "architect", "verifier"]


def test_interrupted_model_request_does_not_restore_spent_credit(tmp_path, monkeypatch):
    from importlib import import_module

    api_module = import_module("webapi.app")
    monkeypatch.setattr(api_module, "_config_for", lambda _: ProviderConfig(provider="mock", model="bounded", max_requests=2))
    started, release, returned = Event(), Event(), Event()
    actual = []
    original = DemoMockProvider.complete
    def block(self, request, config):
        actual.append(request.agent)
        if request.agent == "architect":
            started.set()
            release.wait(25)
            returned.set()
        return original(self, request, config)
    monkeypatch.setattr(DemoMockProvider, "complete", block)
    try:
        with TestClient(create_app(tmp_path)) as client:
            _, pending = pending_run(client)
            path = f"/api/runs/{pending['id']}"
            confirm(client, pending)
            assert started.wait(10)
        with TestClient(create_app(tmp_path)) as client:
            saved = client.get(path).json()
            assert saved["can_resume"] and saved["remaining_budget"]["requests"] == 0
            # Raising the external config cannot grant extra credits to a saved run.
            monkeypatch.setattr(api_module, "_config_for", lambda _: ProviderConfig(provider="mock", model="bounded", max_requests=99))
            assert client.post(path + "/resume", headers={"X-Run-Version": str(saved["run_version"])}).status_code == 202
            limited = wait_status(client, pending["id"], {"failed"})
            assert limited["errors"][0]["code"] == "request_limit"
            assert limited["remaining_budget"]["requests"] == 0 and not limited["can_resume"]
            release.set()
            assert returned.wait(10) and actual == ["analyst", "architect"]
    finally:
        release.set()
