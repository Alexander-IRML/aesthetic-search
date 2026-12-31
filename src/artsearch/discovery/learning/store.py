from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from artsearch.discovery.learning.schemas import BatchPreference, CorpusFeedback


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class LearningStore:
    """Append-only evidence, with separate mutable artifact promotion pointers."""

    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "learning.sqlite3"
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS decisions (
                    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, actor TEXT NOT NULL,
                    session_id TEXT NOT NULL, evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outcomes (
                    decision_id TEXT PRIMARY KEY REFERENCES decisions(id),
                    created_at TEXT NOT NULL, status TEXT NOT NULL, evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS feedback (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL,
                    created_at TEXT NOT NULL, kind TEXT NOT NULL, reviewer TEXT NOT NULL,
                    evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifacts (
                    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS promotions (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
                    artifact_id TEXT, reason TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS learning_decision_time ON decisions(created_at);
                CREATE INDEX IF NOT EXISTS learning_judgment_decision
                    ON feedback(json_extract(evidence, '$.decision_id')) WHERE kind='judgment';
            """)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = None
        try:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        except sqlite3.Error as exc:
            raise RuntimeError(
                f"Acquisition evidence storage failed: {type(exc).__name__}"
            ) from exc
        finally:
            if db is not None:
                db.close()

    def decision(self, evidence: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO decisions VALUES (?, ?, ?, ?, ?)",
                (
                    evidence["id"],
                    evidence["created_at"],
                    evidence["chosen"]["actor"],
                    evidence["session_id"],
                    encode(evidence),
                ),
            )

    def finish(self, decision_id: str, status: str, evidence: dict[str, Any]) -> None:
        if status not in {"completed", "partial", "paused", "error", "interrupted"}:
            raise ValueError("Invalid acquisition outcome")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT status, evidence FROM outcomes WHERE decision_id=?", (decision_id,)
            ).fetchone()
            if previous:
                if tuple(previous) != (status, encode(evidence)):
                    raise ValueError("Acquisition outcome is immutable; conflicting completion")
                return
            db.execute(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?)",
                (decision_id, now(), status, encode(evidence)),
            )

    def recover(self) -> None:
        """Called only after the collector owns its exclusive writer lock."""
        with self.connect() as db:
            db.execute(
                """INSERT INTO outcomes
                SELECT id, ?, 'interrupted', '{}' FROM decisions d
                WHERE NOT EXISTS (SELECT 1 FROM outcomes o WHERE o.decision_id=d.id)""",
                (now(),),
            )

    def get(self, decision_id: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                """SELECT d.evidence, o.status, o.evidence AS outcome
                FROM decisions d LEFT JOIN outcomes o ON o.decision_id=d.id WHERE d.id=?""",
                (decision_id,),
            ).fetchone()
        if row is None:
            raise KeyError("Unknown acquisition decision")
        return {
            **json.loads(row["evidence"]),
            "status": row["status"] or "pending",
            "outcome": json.loads(row["outcome"] or "{}"),
        }

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as db:
            ids = [
                row[0]
                for row in db.execute(
                    "SELECT id FROM decisions ORDER BY created_at DESC LIMIT ?", (limit,)
                )
            ]
        return [self.get(key) for key in ids]

    def submit(self, item: CorpusFeedback | BatchPreference, reviewer: str) -> bool:
        kind = "judgment" if isinstance(item, CorpusFeedback) else "preference"
        evidence = item.model_dump(mode="json")
        ids = (
            [str(item.decision_id)]
            if kind == "judgment"
            else [str(item.left_id), str(item.right_id)]
        )
        for key in ids:
            if self.get(key)["status"] not in {"completed", "partial"}:
                raise ValueError("Only completed or partial collection batches can be judged")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT kind, reviewer, evidence FROM feedback WHERE event_id=?",
                (str(item.event_id),),
            ).fetchone()
            if previous:
                if tuple(previous) != (kind, reviewer, encode(evidence)):
                    raise ValueError("Feedback event ID was already used for another judgment")
                return False
            db.execute(
                "INSERT INTO feedback(event_id,created_at,kind,reviewer,evidence) VALUES (?,?,?,?,?)",
                (str(item.event_id), now(), kind, reviewer, encode(evidence)),
            )
        return True

    def feedback(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [
                {
                    "sequence": row["sequence"],
                    "kind": row["kind"],
                    "reviewer": row["reviewer"],
                    "created_at": row["created_at"],
                    **json.loads(row["evidence"]),
                }
                for row in db.execute("SELECT * FROM feedback ORDER BY sequence")
            ]

    def latest_feedback(self) -> list[dict[str, Any]]:
        latest: dict[tuple[str, ...], dict[str, Any]] = {}
        for row in self.feedback():
            key = (
                (row["reviewer"], "judgment", row["decision_id"])
                if row["kind"] == "judgment"
                else (row["reviewer"], row["objective"], *sorted([row["left_id"], row["right_id"]]))
            )
            latest[key] = row
        return list(latest.values())

    def pending_review(self, limit: int = 12) -> list[dict[str, Any]]:
        """Random pending batches, one per artist, independent of model score."""
        with self.connect() as db:
            rows = db.execute(
                """WITH pending AS (
                SELECT d.id, row_number() OVER (PARTITION BY d.actor ORDER BY random()) AS ordinal
                FROM decisions d JOIN outcomes o ON o.decision_id=d.id
                WHERE o.status='completed' AND NOT EXISTS (
                    SELECT 1 FROM feedback f WHERE f.kind='judgment'
                    AND json_extract(f.evidence,'$.decision_id')=d.id
                )
            ) SELECT id FROM pending WHERE ordinal=1 ORDER BY random() LIMIT ?""",
                (limit,),
            ).fetchall()
        return [self.get(row[0]) for row in rows]

    def save_artifact(self, artifact: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO artifacts VALUES (?, ?, ?)",
                (artifact["id"], artifact["created_at"], encode(artifact)),
            )

    def artifact(
        self, artifact_id: str | None = None, *, promoted: bool = False
    ) -> dict[str, Any] | None:
        with self.connect() as db:
            if promoted:
                row = db.execute("SELECT value FROM settings WHERE key='promoted'").fetchone()
                artifact_id = row[0] if row else ""
                if not artifact_id:
                    return None
            row = (
                db.execute("SELECT evidence FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
                if artifact_id
                else db.execute(
                    "SELECT evidence FROM artifacts ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
            )
        return json.loads(row[0]) if row else None

    def promote(self, artifact_id: str | None, reason: str) -> None:
        if artifact_id and self.artifact(artifact_id) is None:
            raise KeyError("Unknown acquisition model")
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO settings VALUES ('promoted', ?)", (artifact_id or "",)
            )
            db.execute(
                "INSERT INTO promotions(created_at,artifact_id,reason) VALUES (?,?,?)",
                (now(), artifact_id, reason),
            )

    def counts(self) -> dict[str, int]:
        with self.connect() as db:
            return {
                name: int(db.execute(f"SELECT count(*) FROM {name}").fetchone()[0])
                for name in ("decisions", "outcomes", "feedback", "artifacts")
            }
