-- =====================================================================
-- DigimanTeam3 — Where the badge stickers sit on an experience card (D10)
-- NULL means the arrangement was never saved; the frontend then uses its
-- default places. One nullable column, nothing else. Safe to re-run.
-- =====================================================================

ALTER TABLE experience_cards ADD COLUMN IF NOT EXISTS sticker_placements JSONB;
