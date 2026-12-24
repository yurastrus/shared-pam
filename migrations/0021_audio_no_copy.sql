-- SPDX-License-Identifier: AGPL-3.0-only
-- Migration 0021: audio_uploads.no_copy (2026-12-24).
--
-- true = the owner already has this recording: it is classified and cut into
-- segments like any other, then leaves the server at once, without waiting for
-- a confirmed copy, and is not offered for download.
-- Idempotent. Apply BEFORE the code.

BEGIN;

ALTER TABLE audio_uploads ADD COLUMN IF NOT EXISTS no_copy boolean NOT NULL DEFAULT false;

COMMIT;
