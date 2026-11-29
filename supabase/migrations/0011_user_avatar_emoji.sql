-- =====================================================================
-- DigimanTeam3 — emoji avatar of a user (D18)
-- One nullable column on users: a single emoji the user picked through
-- PATCH /api/me. NULL means "none". The database stores no image file:
-- a picture stays a URL in picture_url, and neither column clears the
-- other. Nothing else is touched. Safe to re-run.
-- =====================================================================

ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_emoji VARCHAR(16);
