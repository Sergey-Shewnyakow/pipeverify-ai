FROM apache/airflow:3.3.2-python3.11

USER root
COPY backend/ /opt/pipeverify/backend/
COPY airflow_adapter/ /opt/pipeverify/airflow_adapter/
COPY webapi/__init__.py /opt/pipeverify/webapi/__init__.py
COPY webapi/connectors.py /opt/pipeverify/webapi/connectors.py
RUN chown -R airflow:root /opt/pipeverify

USER airflow
RUN pip install --no-cache-dir \
    "duckdb==1.5.6" \
    "psycopg[binary]>=3.3.6,<4" \
    "clickhouse-connect>=1.11,<2"

ENV PYTHONPATH=/opt/pipeverify
