from pathlib import Path

import pytest

from artsearch.postgres.removals import RemovalCleanupError, object_key_for_cleanup
from artsearch.production.config import ObjectStoreConfig


def test_cleanup_only_accepts_objects_owned_by_configured_bucket_and_prefix():
    config = ObjectStoreConfig(provider="s3", bucket="test-bucket", prefix="artsearch")
    assert object_key_for_cleanup("corpus/a.jpg", "s3://test-bucket/artsearch/corpus/a.jpg", config) == "corpus/a.jpg"
    for uri in ["s3://other/artsearch/corpus/a.jpg", "s3://test-bucket/private/a.jpg", "file:///tmp/a.jpg"]:
        with pytest.raises(RemovalCleanupError):
            object_key_for_cleanup("corpus/a.jpg", uri, config)


def test_local_cleanup_checks_uri_and_store_identity(tmp_path: Path):
    config = ObjectStoreConfig(provider="local", local_root=tmp_path)
    assert object_key_for_cleanup("a.jpg", (tmp_path / "a.jpg").as_uri(), config) == "a.jpg"
    with pytest.raises(RemovalCleanupError):
        object_key_for_cleanup("a.jpg", (tmp_path / "different.jpg").as_uri(), config)
