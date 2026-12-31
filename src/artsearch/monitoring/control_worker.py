from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import signal
import shutil
import subprocess
import sys
from threading import Thread
import time
from typing import Any
import uuid

from artsearch.monitoring.control_state import ControlStateStore
from artsearch.monitoring.curation_loop import ControlLease, CorpusControlConflictError
from artsearch.progress import read_progress


def locked(root: Path) -> bool:
    try:
        lease = ControlLease(root)
    except CorpusControlConflictError:
        return True
    lease.close()
    return False


def age(value: str | None) -> float | None:
    if not value:
        return None
    return max(0, (datetime.now(timezone.utc) - datetime.fromisoformat(value)).total_seconds())


class DetachedControl:
    """Dashboard-side commands and reads; it never owns the execution thread."""

    def __init__(self, root: Path, project: Path, paths: dict[str, str]) -> None:
        self.root, self.project, self.paths = root, project, paths
        self.store = ControlStateStore(root)
        self.pause_file = root / "pause.request"

    def present(self, row: dict[str, Any]) -> bool:
        return (
            locked(self.root / "worker")
            or locked(self.root)
            or (row["state"] in {"starting", "pausing"} and (age(row["updated_at"]) or 0) < 15)
        )

    def request(self, action: str, command_id: str | None = None) -> dict[str, Any]:
        lease = ControlLease(self.root / "commands")
        try:
            row = self.store.read()
            present = self.present(row)
            ack = self.store.command(
                action, command_id or str(uuid.uuid4()), worker_present=present
            )
            if action == "pause" and not ack["replayed"]:
                self.pause_file.touch()
            elif action == "resume" and not present and not ack["replayed"]:
                self._spawn(ack["run_id"])
            return {**self.status(), "command": ack}
        finally:
            lease.close()

    def _spawn(self, run_id: str) -> None:
        command = [sys.executable, "-m", "artsearch.monitoring.control_worker", "--run-id", run_id]
        for key, value in self.paths.items():
            command.extend(["--" + key.replace("_", "-"), value])
        try:
            # Keep diagnostics local and bounded across worker starts.
            with (self.root / "worker.log").open("w", encoding="utf-8") as log:
                child = subprocess.Popen(
                    command,
                    cwd=self.project,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
                Thread(target=child.wait, daemon=True, name="curation-reaper").start()
        except OSError:
            self.store.publish(
                run_id,
                {
                    "loop": {
                        "state": "failed",
                        "message": "Could not start worker. Check local worker.log.",
                    }
                },
                terminal=True,
            )
            raise

    def status(self) -> dict[str, Any]:
        row = self.store.read()
        payload = row["payload"]
        present = self.present(row)
        heartbeat_age = age(row["heartbeat_at"])
        state = row["state"]
        if state not in {"paused", "failed"} and not present:
            state = "interrupted"
        stale = (
            present
            and (heartbeat_age if heartbeat_age is not None else age(row["updated_at"]) or 0) > 15
        )
        loop = {**payload.get("loop", {}), "state": state, "active": present}
        if stale:
            loop["message"] = (
                "Worker heartbeat is stale. Work may still be running; no second worker will start."
            )
        elif state == "interrupted":
            loop["message"] = "Worker stopped unexpectedly. Resume retries saved work."
        elif state == "starting":
            loop["message"] = "Resume accepted. Starting the local worker."
        elif state == "pausing":
            loop["message"] = "Pause requested. Waiting for the current task batch to checkpoint."
        elif not loop.get("message"):
            loop["message"] = "Paused. Ready to resume saved work."
        return {
            **payload,
            "active": present,
            "loop": loop,
            "run_id": row["run_id"],
            "desired_state": row["desired"],
            "revision": row["revision"],
            "heartbeat_age_seconds": heartbeat_age,
            "worker_stale": stale,
            "progress_stalled": (payload.get("job", {}) or {}).get("state") == "running"
            and (age(payload.get("progress", {}).get("updated_at")) or 0) > 300,
            "events": row["events"],
            "last_progress_age_seconds": age(payload.get("progress", {}).get("updated_at")),
            "storage": "local",
            "publication": "separate_downstream_jobs",
        }


def run_worker(service: Any, run_id: str, store: ControlStateStore) -> None:
    """One supervisor per laptop; UI restarts do not interrupt it."""
    lease = ControlLease(service.control_root / "worker")
    pause_file = service.control_root / "pause.request"
    start = time.monotonic()
    try:
        row = store.read()
        if row["run_id"] != run_id:
            return
        if row["desired"] != "running":
            store.publish(run_id, {"loop": {"state": "paused"}}, terminal=True)
            return
        pause_file.unlink(missing_ok=True)
        settings = service._curation_config()
        service.resume()
        while True:
            row = store.read()
            budget_stop = time.monotonic() - start > settings.max_session_seconds
            disk_stop = (
                shutil.disk_usage(service.control_root).free < settings.minimum_free_disk_bytes
            )
            if row["run_id"] != run_id or row["desired"] == "paused" or budget_stop or disk_stop:
                pause_file.touch(exist_ok=True)
                if service.loop.active:
                    service.loop.pause()
            payload = service.status()
            job = payload.get("job") or {}
            if job.get("job_id"):
                payload["progress"] = read_progress(
                    service.jobs_root / job["job_id"] / "progress.json"
                )
            if budget_stop or disk_stop:
                reason = (
                    "Local disk reserve reached" if disk_stop else "Session runtime limit reached"
                )
                payload["loop"]["message"] = reason + (
                    "; pausing at a safe checkpoint."
                    if service.loop.active
                    else "; collection paused."
                )
            terminal = not service.loop.active
            if not store.publish(run_id, payload, terminal=terminal):
                service.close()
                return
            if terminal:
                return
            time.sleep(1)
    except Exception:
        pause_file.touch(exist_ok=True)
        service.close()
        store.publish(
            run_id,
            {
                "loop": {
                    "state": "failed",
                    "message": "Worker setup or storage failed. Inspect data/control/worker.log; Resume retries saved work.",
                }
            },
            terminal=True,
        )
        raise
    finally:
        lease.close()


def main() -> None:
    from artsearch.monitoring.corpus_control import CorpusControlService

    parser = argparse.ArgumentParser(
        description="Local curation worker, launched by dashboard Resume."
    )
    parser.add_argument("--run-id", required=True)
    for name in (
        "app-config-path",
        "filter-config-path",
        "prompt-config-path",
        "production-config-path",
        "bluesky-config-path",
        "discovery-config-path",
    ):
        parser.add_argument("--" + name, required=True, type=Path)
    args = vars(parser.parse_args())
    run_id = args.pop("run_id")
    service = CorpusControlService(**args, worker_mode=True)
    store = ControlStateStore(service.control_root)

    def stop(_signum: int, _frame: Any) -> None:
        (service.control_root / "pause.request").touch(exist_ok=True)
        store.command("pause", str(uuid.uuid4()), worker_present=True)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    run_worker(service, run_id, store)


if __name__ == "__main__":
    main()
