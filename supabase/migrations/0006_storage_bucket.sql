-- =====================================================================
-- DigimanTeam3 — Storage bucket for mission photos and uploads
-- Public read (mission_submissions.image_url stores a public URL).
-- No storage.objects policies: only the backend (service role) uploads.
-- Limits match POST /api/uploads/images (<= 10 MB, includes HEIC/HEIF).
-- Safe to re-run.
-- =====================================================================

INSERT INTO storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
VALUES (
    'digiman-media',
    'digiman-media',
    TRUE,
    10485760,
    ARRAY['image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/heic', 'image/heif']
)
ON CONFLICT (id) DO UPDATE SET
    public             = EXCLUDED.public,
    file_size_limit    = EXCLUDED.file_size_limit,
    allowed_mime_types = EXCLUDED.allowed_mime_types;
