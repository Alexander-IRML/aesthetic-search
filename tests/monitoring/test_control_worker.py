from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
import uuid

import pytest

from artsearch.monitoring.control_state import ControlStateStore
from artsearch.monitoring.control_worker import DetachedControl, locked
from artsearch.progress import ProgressReporter, WorkPaused, read_progress


def wait_for(predicate, timeout: float = 10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.05)
    pytest.fail("Worker did not reach expected state")


def test_command_replay_does_not_undo_a_later_pause_and_stale_worker_cannot_publish(
    tmp_path: Path,
) -> None:
    store = ControlStateStore(tmp_path)
    first_id = str(uuid.uuid4())
    first = store.command("resume", first_id, worker_present=False)
    store.command("pause", str(uuid.uuid4()), worker_present=True)
    replay = store.command("resume", first_id, worker_present=True)
    assert replay["replayed"]
    assert store.read()["desired"] == "paused"
    with pytest.raises(ValueError):
        store.command("pause", first_id, worker_present=True)
    assert store.read()["desired"] == "paused"
    second = store.command("resume", str(uuid.uuid4()), worker_present=False)
    assert first["run_id"] != second["run_id"]
    assert not store.publish(first["run_id"], {"loop": {"state": "running"}})
    assert store.read()["run_id"] == second["run_id"]


def test_heartbeat_does_not_create_fake_progress_events(tmp_path: Path) -> None:
    store = ControlStateStore(tmp_path)
    run_id = store.command("resume", str(uuid.uuid4()), worker_present=False)["run_id"]
    payload = {"loop": {"state": "running"}, "progress": {"sequence": 1, "message": "loading"}}
    store.publish(run_id, payload)
    store.publish(run_id, payload)
    assert len(store.read()["events"]) == 1
    assert store.read()["heartbeat_at"]


def test_detached_worker_survives_new_dashboard_and_pauses_from_other_client(
    tmp_path: Path, monkeypatch
) -> None:
    children = []
    client = DetachedControl(tmp_path, tmp_path, {})

    def spawn(run_id):
        children.append(
            subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).with_name("worker_fixture.py")),
                    str(tmp_path),
                    run_id,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        )

    monkeypatch.setattr(client, "_spawn", spawn)
    try:
        command_id = str(uuid.uuid4())
        response = client.request("resume", command_id)
        replay = client.request("resume", command_id)
        assert response["run_id"] == replay["run_id"]
        assert len(children) == 1
        wait_for(
            lambda: client.status().get("progress", {}).get("counters", {}).get("candidates", 0) > 0
        )
        other = DetachedControl(tmp_path, tmp_path, {})
        assert other.status()["active"]
        other.request("pause", str(uuid.uuid4()))
        wait_for(lambda: not other.status()["active"])
        assert other.status()["loop"]["state"] == "paused"
        saved = json.loads((tmp_path / "curation-loop.json").read_text())
        assert len(saved["expansion_queue"]) == 1
        assert other.status()["events"]
        assert not locked(tmp_path)
        stdout, stderr = children[0].communicate(timeout=3)
        assert children[0].returncode == 0, (stdout, stderr)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)


def test_crashed_worker_is_not_reported_as_running(tmp_path: Path, monkeypatch) -> None:
    client = DetachedControl(tmp_path, tmp_path, {})
    monkeypatch.setattr(client, "_spawn", lambda _: None)
    client.request("resume")
    with client.store._connect() as db:
        db.execute("UPDATE control SET updated_at='2000-01-01T00:00:00+00:00'")
    status = client.status()
    assert not status["active"]
    assert status["loop"]["state"] == "interrupted"


def test_progress_is_bounded_cumulative_and_pause_is_cooperative(tmp_path: Path) -> None:
    path, pause = tmp_path / "progress.json", tmp_path / "pause"
    reporter = ProgressReporter(path, pause)
    reporter.emit("downloading", "Downloading", increments={"candidates": 2})
    reporter.emit("classifying", "Classifying", increments={"candidates": 3})
    assert read_progress(path)["counters"] == {"candidates": 5}
    assert read_progress(path)["sequence"] == 2
    assert not path.with_suffix(".tmp").exists()
    pause.touch()
    with pytest.raises(WorkPaused):
        reporter.checkpoint()
