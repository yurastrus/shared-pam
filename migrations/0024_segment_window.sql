-- SPDX-License-Identifier: AGPL-3.0-only
-- Migration 0024: where the detection sits inside a segment clip (2026-12-26).
--
-- segments.window_start_s   second of the clip where the 3 s to be verified begin. NULL = 0: the clip starts
--                           with the detection (every clip cut on the server, and by hand with shift 0).
--                           Negative = the clip starts after the detection began.
--
-- Idempotent. Apply with scripts.init_pam_segment_window BEFORE the code.

BEGIN;

ALTER TABLE segments ADD COLUMN IF NOT EXISTS window_start_s real;

COMMIT;
