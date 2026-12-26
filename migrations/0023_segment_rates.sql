-- SPDX-License-Identifier: AGPL-3.0-only
-- Migration 0023: random selection of segments with adaptive thresholds (segment_rates.py, 2026-12-26).
--
-- segments.selection_probability   the threshold the detection was drawn with. It changes with place, month
--                                  and the verifiers' pace, so an estimate over all of them needs it as a weight.
--                                  NULL = the segment was not cut by this rule.
-- species.audio_verify_percent     now an override: NULL = automatic (the default), a number = this fixed
--                                  percentage, 0 = never. The old default 1 meant "nobody set it": becomes NULL.
--
-- Idempotent: the conversion runs only while the column is still NOT NULL. Apply with
-- scripts.init_pam_segment_rates BEFORE the code, with the audio worker stopped (the old one cannot read NULL).

BEGIN;

ALTER TABLE segments ADD COLUMN IF NOT EXISTS selection_probability real;

CREATE INDEX IF NOT EXISTS idx_segments_drawn ON segments (upload_date) WHERE selection_probability IS NOT NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
               AND table_name = 'species' AND column_name = 'audio_verify_percent' AND is_nullable = 'NO') THEN
        ALTER TABLE species ALTER COLUMN audio_verify_percent DROP NOT NULL;
        ALTER TABLE species ALTER COLUMN audio_verify_percent DROP DEFAULT;
        UPDATE species SET audio_verify_percent = NULL WHERE audio_verify_percent = 1;
    END IF;
END $$;

COMMIT;
