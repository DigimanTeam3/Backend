-- =====================================================================
-- DigimanTeam3 — Companion post comments (D8a)
-- A public thread under a companion post. One new table, nothing else
-- is touched. RLS is enabled with no policies, as in 0004: only the
-- backend (service-role key) reads or writes it. Safe to re-run.
-- =====================================================================

CREATE TABLE IF NOT EXISTS companion_comments (
    id          BIGSERIAL PRIMARY KEY,
    post_id     BIGINT NOT NULL REFERENCES companion_posts(id) ON DELETE CASCADE,
    author_id   BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    content     VARCHAR(200) NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT ck_companion_comment_content_not_blank CHECK (length(btrim(content)) > 0)
);

CREATE INDEX IF NOT EXISTS idx_companion_comments_post_created
    ON companion_comments (post_id, created_at);

ALTER TABLE companion_comments ENABLE ROW LEVEL SECURITY;
