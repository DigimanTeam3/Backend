-- =====================================================================
-- DigimanTeam3 — Japanese form of the event organizer (D16)
-- One nullable column on events, filled by pipelines/translate_details.py
-- like the other *_ja columns. NULL means "not translated": the API then
-- serves organizerJa as null. Nothing else is touched. Safe to re-run.
-- =====================================================================

ALTER TABLE public.events
    ADD COLUMN IF NOT EXISTS organizer_ja VARCHAR(255);
