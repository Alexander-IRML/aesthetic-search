"""Enforce exclusions at serving and publication boundaries.

Revision ID: 20261003_0005
Revises: 20260909_0004
"""

from alembic import op

revision = "20261003_0005"
down_revision = "20260909_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION product.prune_telemetry(retention interval DEFAULT '30 days')
        RETURNS bigint LANGUAGE plpgsql AS $$
        DECLARE deleted_count bigint;
        BEGIN
          IF retention <= interval '0 days' THEN
            RAISE EXCEPTION 'retention must be positive';
          END IF;
          DELETE FROM product.interaction_events WHERE created_at < now() - retention;
          DELETE FROM product.queries WHERE created_at < now() - retention;
          DELETE FROM product.sessions
            WHERE COALESCE(ended_at, last_seen_at, started_at) < now() - retention;
          GET DIAGNOSTICS deleted_count = ROW_COUNT;
          RETURN deleted_count;
        END $$
    """)
    op.execute("""
        CREATE FUNCTION catalog.artwork_matches_subject(
            a catalog.artworks, subject_type text, subject_key text
        ) RETURNS boolean LANGUAGE sql STABLE AS $$
          SELECT CASE subject_type
            WHEN 'creator' THEN subject_key IN (a.artist_id, a.metadata->>'author_did')
            WHEN 'post' THEN subject_key = a.metadata->>'post_uri'
            WHEN 'media' THEN subject_key IN (a.artwork_id, a.source_id)
              OR EXISTS (SELECT 1 FROM discovery.media m
                         WHERE m.media_id = subject_key AND m.candidate_id = a.source_id)
            WHEN 'blob_hash' THEN subject_key IN (a.file_hash, a.metadata->>'blob_cid')
            WHEN 'source' THEN subject_key = a.source_platform
            ELSE false END
        $$
    """)
    op.execute("""
        CREATE FUNCTION catalog.artwork_is_excluded(a catalog.artworks)
        RETURNS boolean LANGUAGE sql STABLE AS $$
          SELECT EXISTS (
            SELECT 1 FROM discovery.exclusions e
             WHERE e.active AND e.scope IN ('all', 'index', 'publication')
               AND (e.expires_at IS NULL OR e.expires_at > now())
               AND catalog.artwork_matches_subject(a, e.subject_type, e.subject_key)
          )
        $$
    """)
    op.execute("""
        CREATE VIEW catalog.serving_artworks AS
        SELECT a.* FROM catalog.artworks a
         WHERE a.validated AND a.demo_eligible AND a.is_sfw
           AND a.duplicate_of IS NULL AND a.processed_path IS NOT NULL
           AND NOT catalog.artwork_is_excluded(a)
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_artwork_objects_key ON catalog.artwork_objects(object_key)")
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_artworks_author_did
        ON catalog.artworks ((metadata->>'author_did'))
    """)


def downgrade() -> None:
    op.execute("DROP VIEW catalog.serving_artworks")
    op.execute("DROP FUNCTION catalog.artwork_is_excluded(catalog.artworks)")
    op.execute("DROP FUNCTION catalog.artwork_matches_subject(catalog.artworks, text, text)")
    op.execute("DROP INDEX catalog.ix_artwork_objects_key")
    op.execute("DROP INDEX catalog.ix_artworks_author_did")
