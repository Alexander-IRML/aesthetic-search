from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from threading import Lock
from typing import Any


class WorkPaused(Exception):
    """A cooperative stop at a replayable boundary, not a failed image decision."""


class ProgressReporter:
    """One bounded snapshot per subprocess; never stores image bytes or credentials."""

    def __init__(self, path: Path | None = None, pause_file: Path | None = None) -> None:
        self.path = path
        self.pause_file = pause_file
        self._lock = Lock()
        self._snapshot: dict[str, Any] = {"sequence": 0, "counters": {}}

    def emit(
        self, phase: str, message: str, *, increments: dict[str, int] | None = None, **details: Any
    ) -> None:
        if self.path is None:
            return
        with self._lock:
            now = datetime.now(timezone.utc).isoformat()
            counters = dict(self._snapshot["counters"])
            for name, value in (increments or {}).items():
                counters[name] = counters.get(name, 0) + value
            self._snapshot = {
                "sequence": self._snapshot["sequence"] + 1,
                "phase": phase,
                "message": message[:500],
                "updated_at": now,
                "counters": counters,
                **details,
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self._snapshot) + "\n", encoding="utf-8")
            os.replace(temporary, self.path)

    def checkpoint(self) -> None:
        if self.pause_file is not None and self.pause_file.exists():
            self.emit("pausing", "Pause acknowledged at a safe checkpoint.")
            raise WorkPaused()


def read_progress(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}
