"""Bounded in-memory DuckDB execution in a separate process."""

from __future__ import annotations

import multiprocessing as mp
from dataclasses import dataclass
from typing import Any

from .compiler import ident
from .models import Pipeline


class ExecutionError(RuntimeError):
    pass


SQL_TYPES = {"integer": "BIGINT", "text": "VARCHAR", "decimal": "DECIMAL(38,10)",
             "date": "DATE", "datetime": "TIMESTAMP"}


@dataclass(frozen=True)
class TableSnapshot:
    columns: tuple[str, ...]
    types: tuple[str, ...]
    rows: list[dict[str, Any]]


def _execute_worker(connection: Any, pipeline: Pipeline,
                    sources: dict[str, list[dict[str, Any]]], sql: str,
                    stage_sql: dict[str, str]) -> None:
    try:
        import duckdb

        db = duckdb.connect(":memory:", config={
            "threads": "1",
            "memory_limit": "256MB",
            "enable_external_access": "false",
            "allow_community_extensions": "false",
        })
        for source in pipeline.sources:
            fields = ", ".join(
                f"{ident(column.name)} {SQL_TYPES[column.type]}"
                for column in source.input_schema.columns
            )
            db.execute(f"CREATE TABLE {ident(source.id)} ({fields})")
            rows = sources[source.id]
            if rows:
                placeholders = ", ".join("?" for _ in source.input_schema.columns)
                db.executemany(
                    f"INSERT INTO {ident(source.id)} VALUES ({placeholders})",
                    [tuple(row[column.name] for column in source.input_schema.columns) for row in rows],
                )
        def fetch(query: str) -> TableSnapshot:
            cursor = db.execute(query)
            names = tuple(item[0] for item in cursor.description)
            types = tuple(str(item[1]) for item in cursor.description)
            values = cursor.fetchmany(10_001)
            if len(values) > 10_000:
                raise ExecutionError("result row limit exceeded")
            return TableSnapshot(columns=names, types=types,
                                 rows=[dict(zip(names, row)) for row in values])

        result = fetch(sql)
        stages = {name: fetch(query) for name, query in stage_sql.items()}
        connection.send((True, (result, stages)))
        db.close()
    except Exception as error:
        connection.send((False, f"{type(error).__name__}: {error}"))
    finally:
        connection.close()


def execute_pipeline_detailed(
    pipeline: Pipeline,
    sources: dict[str, list[dict[str, Any]]],
    sql: str,
    stage_sql: dict[str, str],
    timeout_seconds: float = 10.0,
) -> tuple[TableSnapshot, dict[str, TableSnapshot]]:
    if timeout_seconds <= 0:
        raise ValueError("timeout must be positive")
    context = mp.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    process = context.Process(target=_execute_worker, args=(child, pipeline, sources, sql, stage_sql))
    process.start()
    child.close()
    try:
        if not parent.poll(timeout_seconds):
            was_alive = process.is_alive()
            if was_alive:
                process.terminate()
                process.join(2)
                if process.is_alive():
                    process.kill()
                    process.join()
                raise ExecutionError(f"execution exceeded {timeout_seconds:g} seconds")
            raise ExecutionError(f"worker exited without result (exit code {process.exitcode})")
        success, payload = parent.recv()
        process.join(2)
        if process.is_alive():
            process.terminate()
            process.join()
        if not success:
            raise ExecutionError(payload)
        return payload
    finally:
        parent.close()


def execute_pipeline(pipeline: Pipeline, sources: dict[str, list[dict[str, Any]]],
                     sql: str, stage_sql: dict[str, str],
                     timeout_seconds: float = 10.0) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Compatibility view used by the original stage-1 CLI."""
    result, stages = execute_pipeline_detailed(pipeline, sources, sql, stage_sql, timeout_seconds)
    return result.rows, {name: table.rows for name, table in stages.items()}
