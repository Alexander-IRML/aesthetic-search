"""Read-only inventory comparison, with explicit per-artwork repair enqueueing."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import sqlite3
from typing import Any

from sqlalchemy import Engine, select, text

from artsearch.ingest.config import AppConfig
from artsearch.postgres.ids import uuid7
from artsearch.postgres.qdrant_outbox import EVENT_TYPE, _eligible_statement
from artsearch.postgres.repositories import OutboxRepository
from artsearch.postgres.schema import artworks, vector_index_points
from artsearch.production.config import QdrantConfig
from artsearch.retrieval.qdrant import model_bundle_version, point_id_for_artwork


def reconcile_corpus(engine: Engine, client: Any, app: AppConfig, config: QdrantConfig) -> dict[str, Any]:
    canonical: set[str] = set()
    eligible: set[str] = set()
    embedding_ready: set[str] = set()
    objects: set[str] = set()
    with engine.connect() as connection:
        canonical = set(connection.execute(select(artworks.c.artwork_id)).scalars())
        eligible = set(connection.execute(text("SELECT artwork_id FROM catalog.serving_artworks")).scalars())
        objects = set(connection.execute(text("SELECT DISTINCT artwork_id FROM catalog.artwork_objects")).scalars())
        ledger = set(connection.execute(select(vector_index_points.c.artwork_id).where(
            vector_index_points.c.collection_name == config.collection_name,
        )).scalars())
        ids = sorted(canonical)
        for start in range(0, len(ids), 256):
            rows = connection.execute(_eligible_statement(), {
                "artwork_ids": ids[start:start + 256], "collection_name": config.collection_name,
                "require_sfw": config.require_sfw, "require_bluesky_accept": config.require_bluesky_accept,
                "clip_dimension": config.clip_dimension, "csd_dimension": config.csd_dimension,
                "clip_model_name": app.models.clip_model_name, "clip_model_version": app.models.clip_model_version,
                "csd_model_name": app.models.csd_model_name, "csd_model_version": app.models.csd_model_version,
            }).mappings()
            embedding_ready.update(str(row["artwork_id"]) for row in rows)
    remote: set[str] = set()
    wrong_bundle: set[str] = set()
    malformed: list[str] = []
    offset = None
    bundle = model_bundle_version(app.models, config)
    while True:
        records, offset = client.scroll(config.collection_name, limit=256, offset=offset,
            with_payload=["artwork_id", "model_bundle_version"], with_vectors=False)
        for record in records:
            payload = record.payload or {}
            artwork_id = str(payload.get("artwork_id", ""))
            if not artwork_id or str(record.id) != point_id_for_artwork(artwork_id):
                malformed.append(str(record.id))
                continue
            remote.add(artwork_id)
            if payload.get("model_bundle_version") != bundle:
                wrong_bundle.add(artwork_id)
        if offset is None:
            break
    differences = {
        "missing_remote": sorted(eligible - remote),
        "ineligible_remote": sorted(remote - eligible),
        "missing_ledger": sorted(eligible - ledger),
        "ineligible_ledger": sorted(ledger - eligible),
        "wrong_model_bundle": sorted(wrong_bundle),
        "eligible_without_object_record": sorted(eligible - objects),
    }
    aliases = {alias.alias_name: alias.collection_name for alias in client.get_aliases().aliases}
    return {
        "read_only": True, "collection": config.collection_name,
        "alias_target": aliases.get(config.alias_name),
        "alias_matches": aliases.get(config.alias_name) == config.collection_name,
        "counts": {"canonical": len(canonical), "eligible": len(eligible), "remote": len(remote),
                   "ledger": len(ledger), "postgres_embedding_ready": len(embedding_ready)},
        "differences": differences, "malformed_remote_points": malformed,
        "local": local_inventory(app),
        # Compact catalog deployments may deliberately omit PostgreSQL vectors.
        # Never enqueue a destructive missing-vector reconciliation for those rows.
        "repairable_artwork_ids": sorted(
            ((remote | ledger) - eligible) & canonical
            | (set().union(*(set(values) for values in differences.values())) & embedding_ready & objects)
        ),
    }


def queue_repairs(engine: Engine, report: dict[str, Any], artwork_ids: Sequence[str]) -> int:
    selected = set(artwork_ids)
    if not selected <= set(report["repairable_artwork_ids"]):
        raise ValueError("repair IDs must be canonical artworks listed as out of sync in this report")
    token = uuid7().hex
    with engine.begin() as connection:
        for artwork_id in sorted(selected):
            connection.execute(text("""
                DELETE FROM ml.vector_index_points WHERE artwork_id = :id AND collection_name = :collection
            """), {"id": artwork_id, "collection": report["collection"]})
            OutboxRepository.enqueue(connection, aggregate_type="artwork", aggregate_id=artwork_id,
                event_type=EVENT_TYPE, payload={"collection_name": report["collection"], "artwork_id": artwork_id},
                idempotency_key=f"reconcile:{token}:{artwork_id}")
    return len(selected)


def local_inventory(app: AppConfig) -> dict[str, Any]:
    if not Path(app.database_path).is_file():
        return {"status": "unavailable"}
    with sqlite3.connect(f"file:{app.database_path}?mode=ro", uri=True) as connection:
        missing = [row[0] for row in connection.execute("""
            SELECT a.artwork_id FROM artworks a LEFT JOIN embeddings e USING (artwork_id)
            WHERE a.validated = 1 AND a.demo_eligible = 1 AND a.duplicate_of IS NULL
              AND (e.artwork_id IS NULL OR e.clip_vector IS NULL OR e.csd_style IS NULL
                OR e.model_name_clip IS NOT ? OR e.model_version_clip IS NOT ?
                OR e.model_name_csd IS NOT ? OR e.model_version_csd IS NOT ?)
            ORDER BY a.artwork_id
        """, (app.models.clip_model_name, app.models.clip_model_version,
                  app.models.csd_model_name, app.models.csd_model_version))]
    return {"status": "read_only", "missing_current_embeddings": len(missing), "artwork_ids": missing}
