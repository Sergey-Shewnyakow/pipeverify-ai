from airflow_adapter.client import AirflowApiClient, AirflowUnavailable


def test_missing_final_xcom_is_reported_as_missing_artifact(monkeypatch):
    client = AirflowApiClient("http://127.0.0.1:8080")

    def missing(*_args, **_kwargs):
        raise AirflowUnavailable("Airflow API returned HTTP 404")

    monkeypatch.setattr(client, "_request", missing)
    assert client.get_xcom_return("dag", "run", "task") is None
