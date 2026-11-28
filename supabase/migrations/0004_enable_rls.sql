-- =====================================================================
-- DigimanTeam3 — Lock the Data API to the backend
-- The backend talks to Supabase only with the service-role key, which
-- bypasses RLS. Enabling RLS with no policies means the publishable/anon
-- key (which may ship to browsers) can read or write nothing.
-- Add a policy here only if the frontend must query a table directly.
-- Safe to re-run.
-- =====================================================================

ALTER TABLE users               ENABLE ROW LEVEL SECURITY;
ALTER TABLE events              ENABLE ROW LEVEL SECURITY;
ALTER TABLE companion_posts     ENABLE ROW LEVEL SECURITY;
ALTER TABLE companion_members   ENABLE ROW LEVEL SECURITY;
ALTER TABLE companion_requests  ENABLE ROW LEVEL SECURITY;
ALTER TABLE participations      ENABLE ROW LEVEL SECURITY;
ALTER TABLE missions            ENABLE ROW LEVEL SECURITY;
ALTER TABLE mission_submissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE badges              ENABLE ROW LEVEL SECURITY;
ALTER TABLE experience_cards    ENABLE ROW LEVEL SECURITY;
ALTER TABLE saved_conditions    ENABLE ROW LEVEL SECURITY;
ALTER TABLE notifications       ENABLE ROW LEVEL SECURITY;
ALTER TABLE chat_messages       ENABLE ROW LEVEL SECURITY;

-- The RPCs take a user id as an argument, so only the backend may call them.
REVOKE EXECUTE ON FUNCTION verify_participation_and_grant_badge(BIGINT, BIGINT, VARCHAR) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION submit_mission_and_unlock_reward(BIGINT, BIGINT, VARCHAR, VARCHAR, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION accept_companion_request(BIGINT, BIGINT, BIGINT) FROM PUBLIC, anon, authenticated;
GRANT  EXECUTE ON FUNCTION verify_participation_and_grant_badge(BIGINT, BIGINT, VARCHAR) TO service_role;
GRANT  EXECUTE ON FUNCTION submit_mission_and_unlock_reward(BIGINT, BIGINT, VARCHAR, VARCHAR, TEXT) TO service_role;
GRANT  EXECUTE ON FUNCTION accept_companion_request(BIGINT, BIGINT, BIGINT) TO service_role;
