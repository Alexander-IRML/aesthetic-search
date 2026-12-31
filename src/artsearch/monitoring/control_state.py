from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator
import uuid
from artsearch.monitoring.curation_loop import CorpusControlConflictError


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ControlStateStore:
    """Local control plane. Heartbeats never wake a cloud database or call Bluesky."""

    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "operations.sqlite3"
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS control (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    run_id TEXT, desired TEXT NOT NULL DEFAULT 'paused',
                    state TEXT NOT NULL DEFAULT 'paused', revision INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL, heartbeat_at TEXT, payload TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS commands (
                    command_id TEXT PRIMARY KEY, action TEXT NOT NULL,
                    run_id TEXT, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT, created_at TEXT NOT NULL, payload TEXT NOT NULL
                );
            """)
            db.execute("INSERT OR IGNORE INTO control(id, updated_at) VALUES (1, ?)", (utc_now(),))

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.row_factory = sqlite3.Row
            with db:
                yield db
        finally:
            db.close()

    def read(self) -> dict[str, Any]:
        with self._connect() as db:
            row = dict(db.execute("SELECT * FROM control WHERE id=1").fetchone())
            row["payload"] = json.loads(row["payload"])
            row["events"] = [
                json.loads(item[0])
                for item in db.execute("SELECT payload FROM events ORDER BY sequence DESC LIMIT 20")
            ]
        return row

    def command(self, action: str, command_id: str, *, worker_present: bool) -> dict[str, Any]:
        if action not in {"resume", "pause"}:
            raise ValueError("Unknown curation command")
        try:
            uuid.UUID(command_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("command_id must be a UUID") from exc
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT * FROM commands WHERE command_id=?", (command_id,)
            ).fetchone()
            if previous:
                if previous["action"] != action:
                    raise ValueError("command_id was already used for a different action")
                return {"command_id": command_id, "run_id": previous["run_id"], "replayed": True}
            row = db.execute("SELECT * FROM control WHERE id=1").fetchone()
            if action == "resume" and worker_present and row["desired"] == "paused":
                raise CorpusControlConflictError(
                    "Pause is still finishing. Wait for Paused before resuming."
                )
            run_id = row["run_id"]
            desired = "running" if action == "resume" else "paused"
            state = row["state"]
            if action == "resume" and not worker_present:
                run_id, state = str(uuid.uuid4()), "starting"
                db.execute("UPDATE control SET payload='{}', heartbeat_at=NULL WHERE id=1")
            elif action == "pause":
                state = "pausing" if worker_present else "paused"
            now = utc_now()
            db.execute(
                """UPDATE control SET run_id=?, desired=?, state=?,
                revision=revision+1, updated_at=? WHERE id=1""",
                (run_id, desired, state, now),
            )
            db.execute(
                "INSERT INTO commands VALUES (?, ?, ?, ?)", (command_id, action, run_id, now)
            )
        return {"command_id": command_id, "run_id": run_id, "replayed": False}

    def publish(self, run_id: str, payload: dict[str, Any], *, terminal: bool = False) -> bool:
        now = utc_now()
        state = payload.get("loop", {}).get("state", "starting")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM control WHERE id=1").fetchone()
            if row["run_id"] != run_id:
                return False  # A superseded worker cannot overwrite a newer operation.
            # Preserve a concurrent pause request until the worker acknowledges it.
            observed = "pausing" if row["desired"] == "paused" and not terminal else state
            db.execute(
                """UPDATE control SET state=?, desired=?, revision=revision+1,
                heartbeat_at=?, payload=? WHERE id=1""",
                (
                    observed,
                    "paused" if terminal else row["desired"],
                    now,
                    json.dumps(payload),
                ),
            )
            old = json.loads(row["payload"])
            progress = payload.get("progress", {})
            old_progress = old.get("progress", {})
            if progress != old_progress or state != old.get("loop", {}).get("state"):
                event = {
                    "at": now,
                    "run_id": run_id,
                    "state": observed,
                    "phase": progress.get("phase", payload.get("loop", {}).get("phase")),
                    "message": progress.get("message") or payload.get("loop", {}).get("message"),
                    "counters": progress.get("counters", {}),
                }
                db.execute(
                    "INSERT INTO events(run_id, created_at, payload) VALUES (?, ?, ?)",
                    (run_id, now, json.dumps(event)),
                )
                db.execute(
                    "DELETE FROM events WHERE sequence <= (SELECT MAX(sequence)-500 FROM events)"
                )
        return True
