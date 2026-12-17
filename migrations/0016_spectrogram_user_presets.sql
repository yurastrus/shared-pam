-- SPDX-License-Identifier: AGPL-3.0-only
-- Personal spectrogram presets and per-user spectrogram settings (2026-12-17).
--
-- * pam_spectrogram_presets.owner_user_id: NULL = a global preset (everyone sees it,
--   only an admin saves or deletes it); a user id = a personal preset, seen and deleted
--   only by its owner. Names are unique among global presets and within one owner.
-- * pam_spectrogram_user_settings: the verifier's last spectrogram view (bands, colours,
--   cleaning, contrast, cleaned sound, page theme), so it follows the login from one
--   browser or device to another. One JSON row per user (main-DB user id).
--
-- Needs 0015_spectrogram_presets.sql. Idempotent; applied by
-- scripts.init_pam_spectrogram_presets (dry run by default, --apply). Old code keeps
-- working on the new schema (it saves global presets only).

BEGIN;

ALTER TABLE pam_spectrogram_presets ADD COLUMN IF NOT EXISTS owner_user_id integer;
ALTER TABLE pam_spectrogram_presets DROP CONSTRAINT IF EXISTS pam_spectrogram_presets_name_uk_key;
CREATE UNIQUE INDEX IF NOT EXISTS pam_spectrogram_presets_global_name
    ON pam_spectrogram_presets (name_uk) WHERE owner_user_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS pam_spectrogram_presets_owner_name
    ON pam_spectrogram_presets (owner_user_id, name_uk) WHERE owner_user_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS pam_spectrogram_user_settings (
    user_id     integer PRIMARY KEY,
    settings    jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

COMMIT;
