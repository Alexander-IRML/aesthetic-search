"""Network-free process fixture for the real detached supervisor."""

from pathlib import Path
import sys
import time

from artsearch.discovery.config import CurationLoopConfig
from artsearch.monitoring.control_state import ControlStateStore
from artsearch.monitoring.control_worker import run_worker
from artsearch.monitoring.curation_loop import CurationLoop
from artsearch.progress import ProgressReporter


class FixtureService:
    def __init__(self, root: Path) -> None:
        self.control_root = root
        self.jobs_root = root / "jobs"
        self.reporter = ProgressReporter(
            self.jobs_root / "fixture" / "progress.json", root / "pause.request"
        )
        self.loop = CurationLoop(
            root,
            inventory=lambda: {
                "discovered_total": 0,
                "nodes": [{"actor": "fixture", "eligible": True, "depth": 0}],
                "artists": ["fixture"],
            },
            execute=self.execute,
            config=self._curation_config,
        )

    def _curation_config(self) -> CurationLoopConfig:
        return CurationLoopConfig(minimum_free_disk_bytes=0)

    def execute(self, *_: object) -> dict:
        for _ in range(300):
            self.reporter.checkpoint()
            self.reporter.emit("classifying", "Fixture batch", increments={"candidates": 1})
            time.sleep(0.05)
        return {}

    def resume(self) -> None:
        self.loop.resume()

    def status(self) -> dict:
        return {"loop": self.loop.status(), "job": {"job_id": "fixture", "state": "running"}}

    def close(self) -> None:
        self.loop.close()


if __name__ == "__main__":
    root, run_id = Path(sys.argv[1]), sys.argv[2]
    run_worker(FixtureService(root), run_id, ControlStateStore(root))
