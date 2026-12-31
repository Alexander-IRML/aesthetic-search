"""Retryable cleanup for approved removals; serving suppression precedes cleanup."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
import uuid

from sqlalchemy import Engine, text

from artsearch.ingest.config import AppConfig
from artsearch.ingest.db import connect, init_db
from artsearch.postgres.repositories import OutboxRepository
from artsearch.production.config import ObjectStoreConfig
from artsearch.production.object_store import ObjectStore, normalize_object_key
from artsearch.retrieval.qdrant import point_id_for_artwork


class RemovalCleanupError(RuntimeError):
    """Cleanup remains pending rather than claiming a partial removal succeeded."""


def removal_requests(engine: Engine, *, limit: int = 100) -> list[dict[str, Any]]:
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT r.request_id, r.subject_type, r.subject_key, r.request_type,
                   r.status, r.reason, r.requester_reference, r.created_at,
                   e.status AS cleanup_status, e.attempts, e.last_error
            FROM discovery.removal_requests r
            LEFT JOIN ingest.outbox_events e
              ON e.event_type = 'corpus.remove_subject'
             AND e.payload->>'request_id' = r.request_id::text
            ORDER BY r.created_at DESC LIMIT :limit
        """), {"limit": limit}).mappings()
        return [dict(row) for row in rows]


def drain_removals(
    engine: Engine, client: Any, store: ObjectStore, object_config: ObjectStoreConfig,
    app: AppConfig, *, worker_id: str, max_events: int = 10,
) -> dict[str, int]:
    """Only approved, durably claimed events can delete bytes or derived vectors.

    All operations are idempotent. A failed object deletion leaves its catalog
    reference for the next retry. The caller must supply the actual corpus store,
    not the serving container's credential-free local object-store configuration.
    """
    if max_events <= 0:
        raise ValueError("max_events must be positive")
    repo = OutboxRepository(engine)
    repo.release_stale()
    summary = {"claimed": 0, "executed": 0, "failed": 0, "artworks_cleaned": 0}
    for _ in range(max_events):
        events = repo.claim(worker_id, limit=1, event_type="corpus.remove_subject")
        if not events:
            break
        event = events[0]
        summary["claimed"] += 1
        try:
            request_id = uuid.UUID(str(event.payload["request_id"]))
            with engine.connect() as connection:
                request = connection.execute(text("""
                    SELECT subject_type, subject_key, status FROM discovery.removal_requests
                    WHERE request_id = :id
                """), {"id": request_id}).mappings().one()
            if request["status"] not in {"approved", "executed"}:
                raise RemovalCleanupError("removal has not been approved")
            subject = dict(request)
            _remember_local_exclusion(app, subject["subject_type"], subject["subject_key"])
            last = ""
            while True:
                with engine.connect() as connection:
                    rows = connection.execute(text("""
                        SELECT a.artwork_id, a.raw_path, a.processed_path, a.source_id
                        FROM catalog.artworks a
                        WHERE catalog.artwork_matches_subject(a, :subject_type, :subject_key)
                          AND a.artwork_id > :last
                        ORDER BY a.artwork_id LIMIT 100
                    """), {**subject, "last": last}).mappings().all()
                if not rows:
                    break
                for row in rows:
                    with engine.begin() as connection:
                        owned = connection.execute(text("""
                            UPDATE ingest.outbox_events SET locked_at = now()
                            WHERE event_id = :id AND locked_by = :worker AND status = 'processing'
                        """), {"id": event.event_id, "worker": worker_id}).rowcount
                        if owned != 1:
                            raise RemovalCleanupError("cleanup lease was lost")
                    if row["source_id"]:
                        _remember_local_exclusion(app, "media", row["source_id"])
                    _clean_artwork(engine, client, store, object_config, app, dict(row))
                    summary["artworks_cleaned"] += 1
                last = rows[-1]["artwork_id"]
                with engine.begin() as connection:
                    owned = connection.execute(text("""
                        UPDATE ingest.outbox_events SET locked_at = now()
                        WHERE event_id = :id AND locked_by = :worker AND status = 'processing'
                    """), {"id": event.event_id, "worker": worker_id}).rowcount
                    if owned != 1:
                        raise RemovalCleanupError("cleanup lease was lost")
            with engine.begin() as connection:
                settled = connection.execute(text("""
                    UPDATE ingest.outbox_events SET status = 'published', published_at = now(),
                      locked_at = NULL, locked_by = NULL, last_error = NULL
                    WHERE event_id = :id AND locked_by = :worker AND status = 'processing'
                """), {"id": event.event_id, "worker": worker_id}).rowcount
                if settled != 1:
                    raise RemovalCleanupError("cleanup lease was lost")
                connection.execute(text("""
                    UPDATE discovery.removal_requests SET status = 'executed', resolved_at = now()
                    WHERE request_id = :id
                """), {"id": request_id})
            summary["executed"] += 1
        except Exception as exc:
            # Provider errors can contain signed URLs. Persist the type, not credentials.
            repo.mark_failed(event.event_id, worker_id, f"removal cleanup failed: {type(exc).__name__}")
            summary["failed"] += 1
    return summary


def _clean_artwork(
    engine: Engine, client: Any, store: ObjectStore, object_config: ObjectStoreConfig,
    app: AppConfig, artwork: dict[str, Any],
) -> None:
    artwork_id = artwork["artwork_id"]
    with engine.begin() as connection:
        connection.execute(text("""
            UPDATE catalog.artworks SET demo_eligible = false, validated = false
            WHERE artwork_id = :id
        """), {"id": artwork_id})
        objects = connection.execute(text("""
            SELECT object_key, object_uri FROM catalog.artwork_objects WHERE artwork_id = :id
        """), {"id": artwork_id}).mappings().all()
    # Delete from old and active ArtSearch collections, not just the current alias.
    for collection in client.get_collections().collections:
        if collection.name.startswith("artworks_"):
            client.delete(collection.name, points_selector=[point_id_for_artwork(artwork_id)], wait=True)
    for obj in objects:
        with engine.connect() as connection:
            shared = connection.execute(text("""
                SELECT EXISTS (SELECT 1 FROM catalog.artwork_objects o
                  JOIN catalog.serving_artworks a USING (artwork_id)
                  WHERE o.object_uri = :uri AND o.artwork_id != :id)
            """), {"uri": obj["object_uri"], "id": artwork_id}).scalar_one()
        if not shared:
            key = object_key_for_cleanup(obj["object_key"], obj["object_uri"], object_config)
            store.delete(key)
            if store.exists(key):
                raise RemovalCleanupError("object is still present after deletion")
    _clean_local_artwork(app, artwork)
    with engine.begin() as connection:
        for table in ("catalog.artwork_objects", "ml.embeddings", "ml.vector_index_points"):
            connection.execute(text(f"DELETE FROM {table} WHERE artwork_id = :id"), {"id": artwork_id})


def object_key_for_cleanup(key: str, uri: str, config: ObjectStoreConfig) -> str:
    parsed = urlsplit(uri)
    if parsed.scheme == "s3":
        prefix = f"{config.prefix}/"
        if config.provider != "s3" or parsed.netloc != config.bucket or not parsed.path.lstrip("/").startswith(prefix):
            raise RemovalCleanupError("object-store configuration does not own this object")
        return parsed.path.lstrip("/")[len(prefix):]
    if config.provider != "local" or parsed.scheme != "file" or parsed.netloc:
        raise RemovalCleanupError("local object requires local cleanup configuration")
    safe_key = normalize_object_key(key)
    expected = (config.local_root / safe_key).resolve()
    if Path(unquote(parsed.path)).resolve() != expected:
        raise RemovalCleanupError("local object-store configuration does not own this object")
    return safe_key


def _remember_local_exclusion(app: AppConfig, subject_type: str, subject_key: str) -> None:
    with connect(app.database_path) as connection:
        init_db(connection)
        connection.execute("""CREATE TABLE IF NOT EXISTS corpus_exclusions (
            subject_type TEXT NOT NULL, subject_key TEXT NOT NULL,
            PRIMARY KEY (subject_type, subject_key))""")
        connection.execute("INSERT OR IGNORE INTO corpus_exclusions VALUES (?, ?)",
                           (subject_type, subject_key))
        connection.commit()


def _clean_local_artwork(app: AppConfig, artwork: dict[str, Any]) -> None:
    paths = {artwork.get("raw_path"), artwork.get("processed_path")}
    with connect(app.database_path) as connection:
        init_db(connection)
        row = connection.execute("SELECT raw_path, processed_path FROM artworks WHERE artwork_id = ?",
                                 (artwork["artwork_id"],)).fetchone()
        if row:
            paths.update(row)
        connection.execute("UPDATE artworks SET demo_eligible = 0, validated = 0 WHERE artwork_id = ?",
                           (artwork["artwork_id"],))
        connection.execute("DELETE FROM embeddings WHERE artwork_id = ?", (artwork["artwork_id"],))
        shared = connection.execute("""
            SELECT raw_path, processed_path FROM artworks
            WHERE artwork_id != ? AND validated = 1
        """, (artwork["artwork_id"],)).fetchall()
        shared_paths = {(app.root_dir / Path(value)).resolve()
                        for row in shared for value in row if value}
        connection.commit()
    for value in paths:
        if not value:
            continue
        path = (app.root_dir / Path(value)).resolve()
        if path in shared_paths:
            continue
        roots = (app.raw_dir.resolve(), app.processed_dir.resolve())
        if not any(path.is_relative_to(root) for root in roots):
            raise RemovalCleanupError("refusing to remove an image outside corpus directories")
        path.unlink(missing_ok=True)
