"""Export old SQLite activity as per-agent files; historical raw prompts are unavailable."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from webapi.agent_traces import AgentTraceWriter


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("local_data"))
    parser.add_argument("--run-id", action="append", help="Export selected run; repeat as needed")
    args = parser.parse_args()
    data_dir = args.data_dir.resolve()
    db = data_dir / "pipeverify.sqlite3"
    with sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True) as con:
        con.row_factory = sqlite3.Row
        run_ids = args.run_id or [row[0] for row in con.execute("SELECT id FROM runs ORDER BY created_at")]
        for run_id in run_ids:
            writer = AgentTraceWriter(data_dir, run_id)
            events = con.execute("SELECT * FROM run_activity WHERE run_id=? ORDER BY id",
                                 (run_id,)).fetchall()
            by_agent: dict[str, list[dict]] = {}
            for row in events:
                by_agent.setdefault(row["agent"], []).append(dict(row))
            for agent, items in by_agent.items():
                path = writer.path(agent)
                if path.exists():
                    print(f"skip existing: {path}")
                    continue
                for item in items:
                    writer.event(item)
                writer.artifact(agent, "примечание к историческому экспорту", {
                    "raw_request_and_response": "Не сохранились в старом журнале; восстановить нельзя.",
                    "source": "run_activity in pipeverify.sqlite3",
                })
                print(path)


if __name__ == "__main__":
    main()
