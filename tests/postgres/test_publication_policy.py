"""Opt-in tests against a disposable database whose name ends in _test."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from types import SimpleNamespace
import uuid

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, insert, text
from sqlalchemy.engine import make_url

from artsearch.discovery.repository import DiscoveryRepository
from artsearch.ingest.config import load_config
from artsearch.postgres.removals import drain_removals
from artsearch.postgres.reconciliation import reconcile_corpus, queue_repairs
from artsearch.postgres.schema import artists, artworks, sessions, queries, interaction_events, artwork_objects
from artsearch.production.config import ObjectStoreConfig, QdrantConfig
from artsearch.production.object_store import LocalObjectStore
from artsearch.retrieval.qdrant import point_id_for_artwork, model_bundle_version


@pytest.fixture
def database():
    url = os.environ.get("ARTSEARCH_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires a disposable ARTSEARCH_TEST_DATABASE_URL")
    parsed = make_url(url)
    if not (parsed.database or "").endswith("_test"):
        pytest.fail("refusing destructive tests against a database without _test suffix")
    engine = create_engine(parsed.set(drivername="postgresql+psycopg"))
    config = Config("alembic.ini")
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
        connection.execute(text("""TRUNCATE catalog.artists, product.sessions,
            discovery.removal_requests, discovery.exclusions, ingest.outbox_events CASCADE"""))
    try:
        yield engine
    finally:
        engine.dispose()


def seed_artwork(engine, *, artwork_id="test-art", **extra):
    with engine.begin() as connection:
        connection.execute(insert(artists).values(artist_id="artist", display_name="Test", folder_name="test"))
        connection.execute(insert(artworks).values(
            artwork_id=artwork_id, artist_id="artist", raw_path="data/raw/a.jpg",
            processed_path="data/processed/a.jpg", source_id="candidate", source_platform="bluesky",
            validated=True, demo_eligible=True, is_sfw=True,
            metadata={"author_did": "did:plc:test", "post_uri": "at://test/post"}, **extra,
        ))


def test_approved_removal_suppresses_serving_even_after_stale_publication(database):
    seed_artwork(database)
    repository = DiscoveryRepository(database)
    request_id = repository.request_removal(subject_type="creator", subject_key="did:plc:test",
        request_type="artist_opt_out", reason="verified by operator")
    with database.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM catalog.serving_artworks")).scalar_one() == 1
    repository.approve_removal(request_id, reviewer="test-reviewer")
    with database.begin() as connection:
        # A stale local snapshot must not override the canonical exclusion.
        connection.execute(text("UPDATE catalog.artworks SET demo_eligible = true, validated = true"))
        assert connection.execute(text("SELECT count(*) FROM catalog.serving_artworks")).scalar_one() == 0
        assert connection.execute(text("SELECT count(*) FROM ingest.outbox_events WHERE event_type='corpus.remove_subject'")).scalar_one() == 1


def test_retention_prunes_old_events_even_for_an_active_session(database):
    old = datetime.now(timezone.utc) - timedelta(days=45)
    session_id, old_query, new_query = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with database.begin() as connection:
        connection.execute(insert(sessions).values(session_id=session_id, client_session_key="test-active", started_at=old))
        for query_id, created_at in [(old_query, old), (new_query, datetime.now(timezone.utc))]:
            connection.execute(insert(queries).values(query_id=query_id, request_id=uuid.uuid4(),
                session_id=session_id, query_modality="image", status="completed", created_at=created_at))
            connection.execute(insert(interaction_events).values(interaction_id=uuid.uuid4(),
                query_id=query_id, session_id=session_id, interaction_type="relevance_feedback", created_at=created_at))
        assert connection.execute(text("SELECT product.prune_telemetry(interval '30 days')")).scalar_one() == 0
        assert connection.execute(text("SELECT query_id FROM product.queries")).scalar_one() == new_query
        assert connection.execute(text("SELECT query_id FROM product.interaction_events")).scalar_one() == new_query
    with pytest.raises(Exception, match="retention must be positive"):
        with database.begin() as connection:
            connection.execute(text("SELECT product.prune_telemetry(interval '0 days')"))


def test_compact_catalog_does_not_treat_missing_postgres_vectors_as_removal(database, tmp_path):
    seed_artwork(database)
    config_path = tmp_path / "config/config.yaml"
    config_path.parent.mkdir()
    config_path.write_text("paths:\n  database: data/artsearch.db\n", encoding="utf-8")
    app = load_config(config_path)
    qdrant = QdrantConfig()
    point = SimpleNamespace(id=point_id_for_artwork("test-art"), payload={
        "artwork_id": "test-art", "model_bundle_version": model_bundle_version(app.models, qdrant),
    })
    client = SimpleNamespace(scroll=lambda *args, **kwargs: ([point], None),
        get_aliases=lambda: SimpleNamespace(aliases=[SimpleNamespace(alias_name=qdrant.alias_name,
            collection_name=qdrant.collection_name)]))
    report = reconcile_corpus(database, client, app, qdrant)
    assert report["differences"]["ineligible_remote"] == []
    assert report["differences"]["missing_ledger"] == ["test-art"]
    assert report["repairable_artwork_ids"] == []
    assert report["read_only"] is True
    with pytest.raises(ValueError, match="repair IDs"):
        queue_repairs(database, report, ["test-art"])


def test_removal_retries_failed_objects_and_keeps_audit(database, tmp_path: Path):
    seed_artwork(database)
    config_path = tmp_path / "config/config.yaml"
    config_path.parent.mkdir()
    config_path.write_text("paths:\n  database: data/artsearch.db\n", encoding="utf-8")
    app = load_config(config_path)
    app.raw_dir.mkdir(parents=True)
    app.processed_dir.mkdir(parents=True)
    source = app.raw_dir / "a.jpg"
    source.write_bytes(b"test artwork")
    (app.processed_dir / "a.jpg").write_bytes(b"derived artwork")
    store = LocalObjectStore(tmp_path / "objects")
    obj = store.put_file(source, "corpus/a.jpg")
    with database.begin() as connection:
        connection.execute(insert(artwork_objects).values(artwork_id="test-art", role="original",
            object_key=obj.key, object_uri=obj.uri, content_sha256=obj.sha256, byte_size=obj.size))
    repository = DiscoveryRepository(database)
    request_id = repository.request_removal(subject_type="media", subject_key="test-art", request_type="source_deletion")
    repository.approve_removal(request_id, reviewer="operator")
    deleted = []
    client = SimpleNamespace(
        get_collections=lambda: SimpleNamespace(collections=[SimpleNamespace(name="artworks_test")]),
        delete=lambda *args, **kwargs: deleted.append((args, kwargs)),
    )

    class FailingStore:
        def delete(self, key):
            raise OSError("temporary failure")

    kwargs = dict(worker_id="test", max_events=1)
    objects = ObjectStoreConfig(provider="local", local_root=store.root)
    failed = drain_removals(database, client, FailingStore(), objects, app, **kwargs)
    assert failed["failed"] == 1 and store.exists(obj.key)
    with database.begin() as connection:
        assert connection.execute(text("SELECT count(*) FROM catalog.artwork_objects")).scalar_one() == 1
        connection.execute(text("UPDATE ingest.outbox_events SET available_at = now()"))
    success = drain_removals(database, client, store, objects, app, **kwargs)
    assert success["executed"] == 1 and not store.exists(obj.key)
    assert not source.exists() and not (app.processed_dir / "a.jpg").exists()
    assert len(deleted) == 2
    with database.connect() as connection:
        assert connection.execute(text("SELECT status FROM discovery.removal_requests")).scalar_one() == "executed"
        assert connection.execute(text("SELECT count(*) FROM catalog.artworks")).scalar_one() == 1
        assert connection.execute(text("SELECT count(*) FROM catalog.serving_artworks")).scalar_one() == 0
    assert drain_removals(database, client, store, objects, app, **kwargs)["claimed"] == 0
