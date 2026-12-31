from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import fcntl
import os
from pathlib import Path
from threading import Event, Lock, Thread
import time
from typing import Any, BinaryIO, Literal

from pydantic import BaseModel, Field

from artsearch.discovery.config import CurationLoopConfig
from artsearch.discovery.learning.service import AcquisitionLearner
from artsearch.progress import WorkPaused


class CorpusControlConflictError(RuntimeError):
    """Only one local corpus writer may own the control directory at a time."""


class ControlLease:
    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.handle: BinaryIO = (root / "writer.lock").open("a+b")
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.handle.close()
            raise CorpusControlConflictError("Corpus curation is running in another worker.") from exc

    def close(self) -> None:
        self.handle.close()


class CurationStep(BaseModel):
    kind: Literal["expand", "refresh"]
    actor: str
    depth: int = Field(default=0, ge=0)
    revisit: bool = False


class LoopState(BaseModel):
    schema_version: Literal[1] = 1
    state: Literal["paused", "running", "pausing", "waiting", "failed"] = "paused"
    phase: str = "idle"
    message: str = "Ready to resume corpus curation."
    cycles: int = 0
    seen_total: int | None = None
    discoveries_since_refresh: int = Field(default=0, ge=0)
    refreshes_completed: int = 0
    refresh_total: int = 0
    refresh_done: int = 0
    expansion_queue: list[CurationStep] = Field(default_factory=list)
    refresh_queue: list[CurationStep] = Field(default_factory=list)
    refreshing: bool = False
    current_actor: str | None = None
    last_summary: dict[str, Any] = Field(default_factory=dict)
    updated_at: str | None = None
    next_cycle_at: str | None = None
    consecutive_partial_failures: int = 0
    partial_failures: int = 0


def expansion_round(nodes: list[dict[str, Any]], revisit_count: int) -> list[CurationStep]:
    eligible = {node["actor"]: node for node in nodes if node.get("eligible")}
    frontier = [node for node in eligible.values() if not node.get("expanded_at")]
    furthest = max((node["depth"] for node in frontier), default=0)
    frontier = sorted(
        (node for node in frontier if node["depth"] == furthest), key=lambda node: node["actor"]
    )
    previous = sorted(
        (node for node in eligible.values() if node.get("expanded_at")),
        key=lambda node: (str(node["expanded_at"]), node["actor"]),
    )[:revisit_count]
    return [
        CurationStep(kind="expand", actor=node["actor"], depth=node["depth"], revisit=revisit)
        for group, revisit in ((frontier, False), (previous, True))
        for node in group
    ]


class CurationLoop:
    """Persist work before execution; pause only between bounded, idempotent steps."""

    def __init__(
        self,
        root: Path,
        *,
        inventory: Callable[[], dict[str, Any]],
        execute: Callable[[CurationStep, CurationLoopConfig], dict[str, Any]],
        config: Callable[[], CurationLoopConfig],
        learning: AcquisitionLearner | None = None,
    ) -> None:
        self.root = root
        self.path = root / "curation-loop.json"
        self.inventory = inventory
        self.execute = execute
        self.config = config
        self.learning = learning
        self._lock = Lock()
        self._stop = Event()
        self._thread: Thread | None = None
        self._state = LoopState()
        self._settings = CurationLoopConfig()
        self._lease: ControlLease | None = None

    @property
    def lease_fd(self) -> int | None:
        with self._lock:
            return self._lease.handle.fileno() if self._lease is not None else None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict[str, Any]:
        with self._lock:
            active = self._thread is not None and self._thread.is_alive()
            state = self._state if active else self._read()
            if not active and state.state in {"running", "waiting", "pausing"}:
                state = state.model_copy(update={
                    "state": "paused", "message": "Worker stopped. Resume to continue saved work.",
                })
            value = state.model_dump(exclude={"expansion_queue", "refresh_queue"})
            value.update(
                active=active,
                expansion_remaining=len(state.expansion_queue),
                refresh_remaining=len(state.refresh_queue),
                refresh_every_discoveries=self._settings.refresh_every_discoveries,
                latest_posts_per_artist=self._settings.latest_posts_per_artist,
                revisit_artists=self._settings.revisit_artists,
            )
            return value

    def resume(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if self._stop.is_set():
                    raise CorpusControlConflictError("Curation is finishing its current step before pausing.")
                return
            lease = ControlLease(self.root)
            try:
                self._state = self._read()
                self._settings = self.config()
                if self.learning is not None:
                    self.learning.begin_session()
                self._lease = lease
                self._stop.clear()
                self._state.state = "running"
                self._state.message = "Resuming corpus curation."
                self._save()
                self._thread = Thread(target=self._run, args=(lease,), daemon=True,
                                      name="artsearch-curation-loop")
                self._thread.start()
            except BaseException:
                self._lease = None
                lease.close()
                raise

    def pause(self) -> None:
        with self._lock:
            self._stop.set()
            if self._thread is not None and self._thread.is_alive():
                self._state.state = "pausing"
                self._state.message = "Finishing the current task batch, then pausing."
                self._save()

    def close(self, timeout: float | None = None) -> None:
        self.pause()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _read(self) -> LoopState:
        if not self.path.exists():
            return LoopState()
        return LoopState.model_validate_json(self.path.read_text(encoding="utf-8"))

    def _save(self) -> None:
        self._state.updated_at = datetime.now(timezone.utc).isoformat()
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(self._state.model_dump_json(indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)

    def _run(self, lease: ControlLease) -> None:
        try:
            while not self._stop.is_set():
                inventory = self.inventory()
                with self._lock:
                    state = self._state
                    total = int(inventory["discovered_total"])
                    if state.seen_total is not None:
                        if total < state.seen_total:
                            raise ValueError("Discovery history moved backwards; restore the matching curation checkpoint.")
                        state.discoveries_since_refresh += total - state.seen_total
                    state.seen_total = total
                    if (
                        not state.refreshing
                        and state.discoveries_since_refresh >= self._settings.refresh_every_discoveries
                    ):
                        state.refresh_queue = [CurationStep(kind="refresh", actor=actor)
                                               for actor in sorted(set(inventory["artists"]))]
                        state.refreshing = True
                        state.refresh_total = len(state.refresh_queue)
                        state.refresh_done = 0
                    if state.refreshing and not state.refresh_queue:
                        state.discoveries_since_refresh -= self._settings.refresh_every_discoveries
                        state.refreshing = False
                        state.refreshes_completed += 1
                        self._save()
                        continue
                    if not state.refreshing and not state.expansion_queue:
                        state.expansion_queue = expansion_round(
                            inventory["nodes"], self._settings.revisit_artists,
                        )
                    queue = state.refresh_queue if state.refreshing else state.expansion_queue
                    decision_id = None
                    eligible = set(inventory["artists"]) if state.refreshing else {
                        node["actor"] for node in inventory["nodes"] if node.get("eligible")
                    }
                    if self.learning is not None and queue and queue[0].actor in eligible:
                        indices = [index for index, candidate in enumerate(queue) if candidate.actor in eligible]
                        choice, decision_id = self.learning.choose(
                            [queue[index].model_dump() for index in indices], inventory,
                            {"refreshing": state.refreshing, "discovered_total": total,
                             "discoveries_since_refresh": state.discoveries_since_refresh,
                             "limits": self._settings.model_dump()},
                        )
                        queue.insert(0, queue.pop(indices[choice]))
                    step = queue[0] if queue else None
                    state.phase = step.kind if step else "waiting"
                    state.current_actor = step.actor if step else None
                    state.message = f"{state.phase.capitalize()}: {step.actor}" if step else "No eligible expansion nodes."
                    state.state = "pausing" if self._stop.is_set() else "running"
                    self._save()
                if self._stop.is_set():
                    if self.learning is not None:
                        self.learning.finish(decision_id, {}, "paused")
                    break
                if step is None:
                    self._wait(self._settings.idle_delay_seconds)
                    continue
                # Recheck policy before executing a saved roster after pause/restart.
                allowed = (
                    step.actor in inventory["artists"] if step.kind == "refresh"
                    else any(node["actor"] == step.actor and node.get("eligible")
                             for node in inventory["nodes"])
                )
                started = time.monotonic()
                try:
                    summary = self.execute(step, self._settings) if allowed else {"skipped": "creator no longer eligible"}
                except WorkPaused:
                    if self.learning is not None:
                        self.learning.finish(decision_id, {"duration_seconds": time.monotonic() - started}, "paused")
                    raise
                except Exception as exc:
                    if self.learning is not None:
                        self.learning.finish(decision_id, {"error_type": type(exc).__name__, "duration_seconds": time.monotonic() - started}, "error")
                    raise
                if self.learning is not None:
                    self.learning.finish(decision_id, {**summary, "duration_seconds": time.monotonic() - started},
                                         "partial" if summary.get("partial_failure") else "completed")
                with self._lock:
                    queue.pop(0)
                    state.last_summary = summary
                    partial = bool(summary.get("partial_failure"))
                    state.partial_failures += int(partial)
                    state.consecutive_partial_failures = state.consecutive_partial_failures + 1 if partial else 0
                    if step.kind == "refresh":
                        state.refresh_done += 1
                    cycle_done = step.kind == "expand" and not state.expansion_queue
                    if cycle_done:
                        state.cycles += 1
                    self._save()
                    if state.consecutive_partial_failures >= 3:
                        raise RuntimeError("Three consecutive artist jobs had errors. Inspect recent jobs before resuming.")
                if cycle_done:
                    self._wait(self._settings.cycle_delay_seconds)
        except WorkPaused:
            self._stop.set()
        except Exception as exc:
            with self._lock:
                self._state.state = "failed"
                self._state.message = f"{type(exc).__name__}: {exc}"
                self._save()
        finally:
            try:
                with self._lock:
                    if self._state.state != "failed":
                        self._state.state = "paused"
                        self._state.message = "Paused. Saved work will continue on Resume."
                    self._state.current_actor = None
                    self._state.next_cycle_at = None
                    self._save()
            finally:
                with self._lock:
                    self._lease = None
                    lease.close()

    def _wait(self, seconds: float) -> None:
        with self._lock:
            self._state.state = "waiting"
            self._state.next_cycle_at = (
                datetime.now(timezone.utc) + timedelta(seconds=seconds)
            ).isoformat()
            self._save()
        self._stop.wait(seconds)
        with self._lock:
            self._state.next_cycle_at = None
