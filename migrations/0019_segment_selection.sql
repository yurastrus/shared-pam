-- SPDX-License-Identifier: AGPL-3.0-only
-- Migration 0019: how a segment was selected, and per-species settings of the
-- server-side audio processing (2026-12-24).
--
-- segments.selection_method
--   random    confidence-stratified or plain random draw. The ONLY segments the
--             accuracy metrics (evaluation) may use.
--   priority  picked for its expected benefit (new species / territory / month).
--             Such a pick is unusual by design, so its error rate says nothing
--             about the classifier in general.
--   window    all detections of a time window chosen by a person.
--   NULL      unknown; excluded from the metrics like everything not random.
--
-- species.audio_min_confidence   detections below it are not stored by the
--                                server-side classifier (the CSV import keeps its
--                                own threshold)
-- species.audio_verify_percent   share of the stored detections cut for
--                                verification, in percent
--   Both are NOT NULL with a DEFAULT, so a species added by any path gets them.
--
-- Existing segments are filled by scripts.init_pam_segment_selection, which also
-- applies this file (dry run by default). Idempotent. Adding a column with a
-- constant default does not rewrite the table (PostgreSQL 11+).
-- Apply BEFORE the code: the new code reads and writes these columns.

BEGIN;

ALTER TABLE segments ADD COLUMN IF NOT EXISTS selection_method varchar(16);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_segments_selection_method') THEN
        ALTER TABLE segments ADD CONSTRAINT ck_segments_selection_method
            CHECK (selection_method IN ('random', 'priority', 'window'));
    END IF;
END $$;

ALTER TABLE species ADD COLUMN IF NOT EXISTS audio_min_confidence numeric(4,3) NOT NULL DEFAULT 0.9;
ALTER TABLE species ADD COLUMN IF NOT EXISTS audio_verify_percent numeric(5,2) NOT NULL DEFAULT 1;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_species_audio_min_confidence') THEN
        ALTER TABLE species ADD CONSTRAINT ck_species_audio_min_confidence
            CHECK (audio_min_confidence BETWEEN 0 AND 1);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_species_audio_verify_percent') THEN
        ALTER TABLE species ADD CONSTRAINT ck_species_audio_verify_percent
            CHECK (audio_verify_percent BETWEEN 0 AND 100);
    END IF;
END $$;

COMMIT;
