from __future__ import annotations

import json
from pathlib import Path
from threading import Event
import time

import pytest

from artsearch.discovery.config import CurationLoopConfig
from artsearch.monitoring.curation_loop import (
    ControlLease,
    CorpusControlConflictError,
    CurationLoop,
    LoopState,
    expansion_round,
)


def node(actor: str, depth: int, expanded_at: str | None = None, **extra: object) -> dict:
    return {"actor": actor, "depth": depth, "expanded_at": expanded_at, "eligible": True, **extra}


def wait_until(predicate, timeout: float = 3) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            pytest.fail("curation worker did not reach expected state")
        time.sleep(0.01)


def test_round_uses_deepest_unexpanded_plus_twenty_oldest_revisits() -> None:
    nodes = [node("shallow", 1), node("deep", 4), node("blocked", 9, eligible=False)]
    nodes.extend(node(f"old-{i:02}", 2, f"2026-01-{i + 1:02}") for i in range(25))
    plan = expansion_round(nodes, 20)
    assert [step.actor for step in plan] == ["deep", *(f"old-{i:02}" for i in range(20))]
    assert plan[0].depth == 4
    assert not plan[0].revisit
    assert all(step.revisit for step in plan[1:])


def test_learning_records_decision_before_work_and_censors_pause(tmp_path: Path) -> None:
    from artsearch.discovery.learning.config import LearningConfig
    from artsearch.discovery.learning.service import AcquisitionLearner
    from artsearch.progress import WorkPaused

    learner = AcquisitionLearner(tmp_path / "learning", LearningConfig())
    inventory = {"discovered_total": 0, "nodes": [node("a", 0), node("blocked", 9, eligible=False)], "artists": ["a"]}
    calls = []

    def execute(step, _config):
        decision = learner.store.recent(1)[0]
        assert decision["chosen"]["actor"] == "a"
        assert decision["status"] == "pending"
        assert all(choice["action"]["actor"] != "blocked" for choice in decision["choices"])
        calls.append(step.actor)
        if len(calls) == 1:
            raise WorkPaused()
        loop.pause()
        return {"counters": {"imported": 2}, "samples": []}

    loop = CurationLoop(tmp_path, inventory=lambda: inventory, execute=execute,
                        config=CurationLoopConfig, learning=learner)
    loop.resume()
    wait_until(lambda: not loop.active)
    assert learner.store.recent(1)[0]["status"] == "paused"
    assert loop.status()["expansion_remaining"] == 1
    loop.resume()
    wait_until(lambda: not loop.active)
    assert [item["status"] for item in learner.store.recent()] == ["completed", "paused"]
    assert calls == ["a", "a"]


def test_pause_persists_pending_work_and_resume_refreshes_at_100_unique_dids(tmp_path: Path) -> None:
    inventory = {
        "discovered_total": 50,
        "nodes": [node("frontier", 3), node("revisit", 0, "2026-01-01")],
        "artists": ["artist-a", "artist-b", "artist-b"],
    }
    calls = []
    entered = Event()
    release = Event()

    def execute(step, config):
        calls.append((step.kind, step.actor))
        if step.actor == "frontier":
            entered.set()
            assert release.wait(3)
            inventory["discovered_total"] = 155
            inventory["nodes"][0]["expanded_at"] = "2026-09-01"
        if step.actor == "artist-b":
            second.pause()
        return {"accepted": 1}

    first = CurationLoop(tmp_path, inventory=lambda: inventory, execute=execute,
                         config=CurationLoopConfig)
    first.resume()
    assert entered.wait(2)
    first.resume()  # Idempotent double-click does not create another owner.
    first.pause()
    assert first.status()["state"] == "pausing"
    release.set()
    first.close(3)
    assert calls == [("expand", "frontier")]
    assert first.status()["expansion_remaining"] == 1

    second = CurationLoop(tmp_path, inventory=lambda: inventory, execute=execute,
                          config=CurationLoopConfig)
    assert second.status()["state"] == "paused"
    second.resume()
    wait_until(lambda: not second.active)
    assert calls[1:] == [("refresh", "artist-a"), ("refresh", "artist-b")]
    assert second.status()["refresh_done"] == 2
    assert second.status()["expansion_remaining"] == 1

    # Completing the scan keeps the five discoveries above the threshold.
    def finish(step, config):
        calls.append((step.kind, step.actor))
        third.pause()
        return {}

    third = CurationLoop(tmp_path, inventory=lambda: inventory, execute=finish,
                         config=CurationLoopConfig)
    third.resume()
    wait_until(lambda: not third.active)
    assert calls[-1] == ("expand", "revisit")
    assert third.status()["discoveries_since_refresh"] == 5
    assert third.status()["refreshes_completed"] == 1


def test_failure_stops_loop_and_resume_retries_same_artist(tmp_path: Path) -> None:
    inventory = {"discovered_total": 0, "nodes": [node("a", 0)], "artists": ["a"]}
    calls = []

    def execute(step, config):
        calls.append(step.actor)
        if len(calls) == 1:
            raise RuntimeError("download failed")
        loop.pause()
        return {"imported": 1}

    loop = CurationLoop(tmp_path, inventory=lambda: inventory, execute=execute,
                        config=CurationLoopConfig)
    loop.resume()
    wait_until(lambda: not loop.active)
    assert loop.status()["state"] == "failed"
    assert loop.status()["expansion_remaining"] == 1
    loop.resume()
    wait_until(lambda: not loop.active)
    assert calls == ["a", "a"]


def test_duplicate_discoveries_do_not_trigger_refresh_and_idle_pause_is_immediate(tmp_path: Path) -> None:
    inventory = {"discovered_total": 1000, "nodes": [node("a", 0)], "artists": ["a"]}
    calls = []

    def execute(step, config):
        calls.append(step.kind)
        return {"duplicate_creator_ids": 300}

    loop = CurationLoop(tmp_path, inventory=lambda: inventory, execute=execute,
                        config=CurationLoopConfig)
    loop.resume()
    wait_until(lambda: loop.status()["state"] == "waiting")
    loop.close(1)
    assert not loop.active
    assert calls == ["expand"]
    assert loop.status()["discoveries_since_refresh"] == 0


def test_writer_lease_blocks_second_dashboard_and_corrupt_state_fails_closed(tmp_path: Path) -> None:
    loop = CurationLoop(tmp_path, inventory=lambda: {}, execute=lambda *_: {},
                        config=CurationLoopConfig)
    lease = ControlLease(tmp_path)
    try:
        with pytest.raises(CorpusControlConflictError):
            loop.resume()
    finally:
        lease.close()
    loop.path.write_text("not json", encoding="utf-8")
    with pytest.raises(ValueError):
        loop.resume()
    # Failed validation releases ownership.
    ControlLease(tmp_path).close()


def test_restart_rechecks_exclusions_and_keeps_scan_cursor(tmp_path: Path) -> None:
    from artsearch.monitoring.curation_loop import CurationStep

    saved = LoopState(
        state="running", seen_total=5, discoveries_since_refresh=100,
        refreshing=True, refresh_total=2, refresh_done=1,
        refresh_queue=[CurationStep(kind="refresh", actor="now-blocked")],
    )
    (tmp_path / "curation-loop.json").write_text(saved.model_dump_json(), encoding="utf-8")
    calls = []
    loop = CurationLoop(
        tmp_path,
        inventory=lambda: {"discovered_total": 5, "nodes": [], "artists": []},
        execute=lambda *args: calls.append(args), config=CurationLoopConfig,
    )
    assert loop.status()["state"] == "paused"
    loop.resume()
    wait_until(lambda: loop.status()["refreshes_completed"] == 1)
    loop.close(2)
    assert calls == []
    assert json.loads(loop.path.read_text())["refresh_done"] == 2


def test_checkpoint_failure_still_releases_writer_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = CurationLoop(tmp_path, inventory=lambda: {}, execute=lambda *_: {},
                        config=CurationLoopConfig)
    lease = ControlLease(tmp_path)
    loop._lease = lease
    loop._stop.set()

    def fail_save() -> None:
        raise OSError("disk full")

    monkeypatch.setattr(loop, "_save", fail_save)
    with pytest.raises(OSError, match="disk full"):
        loop._run(lease)
    assert loop.lease_fd is None
    ControlLease(tmp_path).close()
