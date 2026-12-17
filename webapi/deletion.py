"""Confirmed deletion of owned local data, fenced against concurrent run changes."""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
import shutil
import stat
from uuid import uuid4


class DeletionError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def _plan(con, project_id, source_id=None):
    project = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if not project:
        raise DeletionError("Проект не найден.", 404)
    sources = con.execute("SELECT id,file,source_json FROM sources WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
    selected = next((item for item in sources if item["id"] == source_id), None)
    if source_id is not None and selected is None:
        raise DeletionError("Источник не найден в этом проекте.", 404)
    runs = con.execute("SELECT id,status,run_version,source_ids_json FROM runs WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
    if source_id is not None:
        runs = [row for row in runs if source_id in json.loads(row["source_ids_json"])]
    exports = []
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='airflow_dag_versions'").fetchone():
        exports = con.execute("SELECT id,state,validation_status,test_status FROM airflow_dag_versions WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
    blocked = any(row["status"] in {"queued", "running"} for row in runs)
    if source_id is None:
        blocked |= any(row["validation_status"] == "queued" or row["test_status"] in {"queued", "scheduled", "running"} for row in exports)
    identity = {"project": dict(project), "source_id": source_id,
                "sources": [dict(selected)] if selected is not None else [dict(row) for row in sources],
                "runs": [dict(row) for row in runs]}
    if source_id is None:
        identity["exports"] = [dict(row) for row in exports]
        identity["connections"] = [row[0] for row in con.execute("SELECT id FROM data_connections WHERE project_id=? ORDER BY id", (project_id,))]
    token = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    public = {"project_id": project_id, "source_id": source_id,
              "name": selected["file"] if selected is not None else project["name"],
              "source_count": 1 if selected is not None else len(sources), "run_count": len(runs),
              "blocked": bool(blocked), "token": token}
    return public, runs, selected


def preview_deletion(store, project_id, source_id=None):
    with store.connection() as con:
        con.execute("BEGIN")
        return _plan(con, project_id, source_id)[0]


def _owned(path: Path, parent: Path, root: Path | None = None):
    root = (root or parent).resolve()
    parent = parent.resolve()
    resolved = path.resolve()
    if not parent.is_relative_to(root) or resolved == parent or not resolved.is_relative_to(parent):
        raise DeletionError("Путь удаляемых данных выходит за каталог приложения.")
    for candidate in [path, *path.parents]:
        if candidate == root:
            break
        if candidate.is_symlink() or (candidate.exists() and getattr(candidate.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise DeletionError("Удаление через ссылку на другой каталог запрещено.")
    if path.is_dir():
        for child in path.rglob("*"):
            if child.is_symlink() or (child.exists() and getattr(child.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise DeletionError("Удаляемый каталог содержит ссылки на другие файлы.")
    return resolved


def delete_owned(store, project_id, token, source_id=None, *, inflight=()):
    moved = []
    quarantine = store.root / ".deleting" / uuid4().hex
    with store.connection() as con:
        con.execute("BEGIN IMMEDIATE")
        plan, runs, selected = _plan(con, project_id, source_id)
        if plan["blocked"] or set(inflight) & {row["id"] for row in runs}:
            raise DeletionError("Сначала дождитесь завершения связанных задач или остановите их и дождитесь завершения обращения к модели.")
        if plan["token"] != token:
            raise DeletionError("Состав данных изменился. Закройте окно удаления и откройте его снова.")
        project_path = store.project_dir(project_id)
        paths = [(project_path, store.root / "projects")] if source_id is None else [(project_path / selected["file"], project_path)]
        paths.extend((store.root / "agent_traces" / row["id"], store.root / "agent_traces") for row in runs)
        # Validate all paths before the first move; never touch originals or external DAGs.
        checked = [_owned(path, parent, store.root) for path, parent in paths]
        _owned(quarantine, store.root)
        try:
            quarantine.mkdir(parents=True)
            for index, path in enumerate(checked):
                if path.exists():
                    destination = quarantine / str(index)
                    path.rename(destination)
                    moved.append((path, destination))
            for row in runs:
                con.execute("DELETE FROM run_activity WHERE run_id=?", (row["id"],))
                con.execute("DELETE FROM runs WHERE id=?", (row["id"],))
            if source_id is None:
                if con.execute("SELECT 1 FROM sqlite_master WHERE name='airflow_dag_versions'").fetchone():
                    con.execute("DELETE FROM airflow_dag_events WHERE export_id IN (SELECT id FROM airflow_dag_versions WHERE project_id=?)", (project_id,))
                    con.execute("DELETE FROM airflow_dag_versions WHERE project_id=?", (project_id,))
                con.execute("DELETE FROM sources WHERE project_id=?", (project_id,))
                con.execute("DELETE FROM data_connections WHERE project_id=?", (project_id,))
                con.execute("DELETE FROM projects WHERE id=?", (project_id,))
            else:
                con.execute("DELETE FROM sources WHERE project_id=? AND id=?", (project_id, source_id))
            con.commit()
        except Exception:
            con.rollback()
            for path, destination in reversed(moved):
                destination.rename(path)
            if quarantine.exists():
                quarantine.rmdir()
            raise
    cleanup_pending = False
    try:
        _owned(quarantine, store.root / ".deleting")
        shutil.rmtree(quarantine)
    except OSError:
        cleanup_pending = True
        logging.getLogger(__name__).exception("Owned deletion cleanup pending")
    return {"deleted": True, "deleted_run_ids": [row["id"] for row in runs], "cleanup_pending": cleanup_pending}
