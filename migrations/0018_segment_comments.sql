-- SPDX-License-Identifier: AGPL-3.0-only
-- Verifier comments on verification segments (2026-12-17).
--
-- A free comment a verifier leaves on a segment from /pam/verification/verify (other
-- species heard, what the sound was confused with...). One row per (segment, user);
-- saved when the user answers yes / no / don't know and also on "skip", so a skipped
-- segment shown again brings the comment back. An empty comment deletes the row.
-- Separate from segment_verifications on purpose: skips leave no verification row,
-- and the consensus trigger on that table stays untouched.
--
-- Idempotent; applied by scripts.init_pam_segment_comments (dry run, --apply).
-- Without the table the page hides the comment field.

BEGIN;

CREATE TABLE IF NOT EXISTS pam_segment_comments (
    segment_id  bigint NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
    user_id     integer NOT NULL,                      -- main-DB user id
    comment     text NOT NULL CHECK (char_length(comment) BETWEEN 1 AND 500),
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (segment_id, user_id)
);
CREATE INDEX IF NOT EXISTS pam_segment_comments_user ON pam_segment_comments (user_id);

COMMIT;
