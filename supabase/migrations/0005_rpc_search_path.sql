-- =====================================================================
-- DigimanTeam3 — Pin search_path on the RPCs
-- Fixes Supabase advisor lint 0011 (function_search_path_mutable):
-- without it a caller could shadow public tables with its own schema.
-- Safe to re-run.
-- =====================================================================

ALTER FUNCTION verify_participation_and_grant_badge(BIGINT, BIGINT, VARCHAR) SET search_path = public, pg_temp;
ALTER FUNCTION submit_mission_and_unlock_reward(BIGINT, BIGINT, VARCHAR, VARCHAR, TEXT) SET search_path = public, pg_temp;
ALTER FUNCTION accept_companion_request(BIGINT, BIGINT, BIGINT) SET search_path = public, pg_temp;
