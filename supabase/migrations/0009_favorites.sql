-- =====================================================================
-- DigimanTeam3 — Event favorites (D13)
-- A heart a signed-in user puts on an event. One new table, nothing
-- else is touched. RLS is enabled with no policies, as in 0004 and
-- 0007: only the backend (service-role key) reads or writes it.
-- The primary key makes a second heart on the same event a no-op
-- (ON CONFLICT DO NOTHING). Safe to re-run.
-- =====================================================================

CREATE TABLE IF NOT EXISTS favorites (
    user_id     BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_id    BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, event_id)
);

-- My Page list: newest heart first for one user.
CREATE INDEX IF NOT EXISTS idx_favorites_user_created
    ON favorites (user_id, created_at DESC);

ALTER TABLE favorites ENABLE ROW LEVEL SECURITY;
