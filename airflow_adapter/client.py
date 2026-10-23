"""Minimal Airflow 3 public REST API client used only by the web adapter."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen


class AirflowUnavailable(RuntimeError):
    pass


class AirflowApiClient:
    def __init__(self, base_url: str | None = None, *, token: str | None = None,
                 username: str | None = None, password: str | None = None,
                 timeout: float = 4.0):
        self.base_url = (base_url or os.getenv("PIPEVERIFY_AIRFLOW_TEST_API_URL", "")).rstrip("/")
        self.token = token or os.getenv("PIPEVERIFY_AIRFLOW_API_TOKEN")
        self.username = username or os.getenv("PIPEVERIFY_AIRFLOW_API_USERNAME")
        self.password = password or os.getenv("PIPEVERIFY_AIRFLOW_API_PASSWORD")
        self.timeout = timeout
        self._cached_token: str | None = self.token
        if self.base_url:
            parsed = urlparse(self.base_url)
            if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise AirflowUnavailable("Airflow API must use HTTPS outside localhost")

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def _request(self, method: str, path: str, payload=None, *, allow_error: bool = False,
                 authenticate: bool = True):
        if not self.base_url:
            raise AirflowUnavailable("Airflow test API is not configured")
        url = self.base_url + path
        body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        token = self._auth_token() if authenticate else None
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(url, data=body, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read(2_000_000)
                return response.status, (json.loads(raw) if raw else {})
        except HTTPError as error:
            if allow_error:
                try:
                    raw = error.read(100_000)
                    detail = json.loads(raw) if raw else {}
                except Exception:
                    detail = {}
                return error.code, detail
            if error.code in {401, 403}:
                self._cached_token = None
            raise AirflowUnavailable(f"Airflow API returned HTTP {error.code}") from None
        except (URLError, TimeoutError, OSError, json.JSONDecodeError):
            raise AirflowUnavailable("Airflow test environment is unavailable") from None

    def _auth_token(self) -> str | None:
        if self._cached_token:
            return self._cached_token
        if self.username and self.password:
            status, result = self._request("POST", "/auth/token", {
                "username": self.username, "password": self.password,
            }, allow_error=True, authenticate=False)
        else:
            status, result = self._request("GET", "/auth/token", allow_error=True,
                                           authenticate=False)
        if status >= 400:
            raise AirflowUnavailable("Could not authenticate to Airflow API")
        token = result.get("access_token") or result.get("token")
        if not token:
            # Some local test installations disable auth and return an empty response.
            return None
        self._cached_token = str(token)
        return self._cached_token

    def upsert_connection(self, connection: dict) -> None:
        connection_id = quote(connection["connection_id"], safe="")
        status, _ = self._request("POST", "/api/v2/connections", connection,
                                  allow_error=True)
        if status == 409:
            status, _ = self._request("PATCH", f"/api/v2/connections/{connection_id}",
                                      connection, allow_error=True)
        if status not in {200, 201}:
            raise AirflowUnavailable(f"Airflow rejected connection setup (HTTP {status})")

    def dag_details(self, dag_id: str) -> dict:
        _, result = self._request("GET", f"/api/v2/dags/{quote(dag_id, safe='')}/details")
        return result

    def wait_for_dag(self, dag_id: str, timeout_seconds: float = 30) -> dict:
        deadline = time.monotonic() + timeout_seconds
        last_error = None
        while time.monotonic() < deadline:
            try:
                return self.dag_details(dag_id)
            except AirflowUnavailable as error:
                last_error = error
                if "HTTP 404" not in str(error):
                    raise
                time.sleep(1)
        raise AirflowUnavailable("Airflow did not import the generated DAG before timeout") from last_error

    def trigger_dag(self, dag_id: str, run_id: str) -> dict:
        _, result = self._request("POST", f"/api/v2/dags/{quote(dag_id, safe='')}/dagRuns", {
            "dag_run_id": run_id,
            "logical_date": datetime.now(timezone.utc).isoformat(),
            "conf": {},
        })
        return result

    def get_run(self, dag_id: str, run_id: str) -> dict:
        _, result = self._request("GET", (
            f"/api/v2/dags/{quote(dag_id, safe='')}/dagRuns/{quote(run_id, safe='')}"))
        return result

    def get_task_instances(self, dag_id: str, run_id: str) -> list[dict]:
        _, result = self._request("GET", (
            f"/api/v2/dags/{quote(dag_id, safe='')}/dagRuns/{quote(run_id, safe='')}/taskInstances"))
        return result.get("task_instances", [])

    def get_xcom_return(self, dag_id: str, run_id: str, task_id: str):
        path = (f"/api/v2/dags/{quote(dag_id, safe='')}/dagRuns/{quote(run_id, safe='')}"
                f"/taskInstances/{quote(task_id, safe='')}/xcomEntries/return_value")
        try:
            _, result = self._request("GET", path)
        except AirflowUnavailable as error:
            if "HTTP 404" in str(error):
                return None
            raise
        value = result.get("value")
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value

    def get_task_log(self, dag_id: str, run_id: str, task_id: str, try_number: int = 1) -> str:
        path = (f"/api/v2/dags/{quote(dag_id, safe='')}/dagRuns/{quote(run_id, safe='')}"
                f"/taskInstances/{quote(task_id, safe='')}/logs/{max(1, try_number)}")
        _, result = self._request("GET", path)
        if isinstance(result, dict):
            content = result.get("content", "")
            if isinstance(content, list):
                return "\n".join(map(str, content))
            return str(content)
        return str(result)


def sanitize_error(value: str, *, limit: int = 2000) -> str:
    value = re.sub(r"(?i)(password|passwd|token|secret)(\s*[=:]\s*)[^\s,;]+",
                   r"\1\2[redacted]", value)
    value = re.sub(r"(?i)(://[^:/\s]+:)[^@/\s]+(@)", r"\1[redacted]\2", value)
    return value[-limit:]
