-- SPDX-License-Identifier: AGPL-3.0-only
-- Migration 0012 — weighted closing rule for verification segments.
--
-- PURPOSE (owner's request 2026-12-07, mirrors the camera-trap rule)
--   A vote weighs confirmed / (n + k) per (person, species), where n and
--   confirmed grade the person's earlier votes on that species against the
--   other people (app/pam/consensus.py, app/pam/verifier_weights.py).
--   A pending segment closes when the majority rule (>= 2 yes/no votes,
--   >= 2/3 one way) picks a side AND that side leads by >= threshold points.
--
-- CHANGES
--   1. pam_settings (key, value, updated_at, updated_by): threshold and k,
--      edited on /<lang>/pam/admin/verifier-weights. Keys:
--        weighted_consensus_threshold  (1.0 .. 3.0, default 1.49)
--        verifier_experience_k         (0 .. 100,   default 10)
--        consensus_mode                ('majority' switches the weights off)
--   2. pam_verifier_weights (user_id, species_id, n, confirmed, updated_at),
--      rebuilt as a whole by the app (nightly or by the admin button).
--   3. update_segment_stats(): the stats, status and dvm bookkeeping are as in
--      migration 0004; the only change is the extra weighted condition.
--
-- FALLBACK
--   While pam_verifier_weights is empty, or consensus_mode = 'majority', the
--   trigger applies the historical 2/3 rule exactly. Segments already
--   completed / archived are judged by the 2/3 rule alone (a correction that
--   keeps the majority never reopens them).
--   The defaults below MUST equal app/pam/consensus.py (a test checks it).
--
-- SAFETY
--   Idempotent (IF NOT EXISTS, CREATE OR REPLACE). No data is modified.
--   Apply with scripts/init_pam_weighted_consensus.py (dry run by default).

CREATE TABLE IF NOT EXISTS pam_settings (
    key        VARCHAR(64) PRIMARY KEY,
    value      TEXT        NOT NULL,
    updated_at TIMESTAMP   NOT NULL DEFAULT now(),
    updated_by VARCHAR(150)
);

CREATE TABLE IF NOT EXISTS pam_verifier_weights (
    user_id    INTEGER   NOT NULL,
    species_id INTEGER   NOT NULL,
    n          INTEGER   NOT NULL,
    confirmed  INTEGER   NOT NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, species_id)
);

CREATE OR REPLACE FUNCTION public.update_segment_stats()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE
    consensus_threshold decimal := 2.0/3.0;
    c_threshold_default CONSTANT numeric := 1.49;
    c_k_default CONSTANT numeric := 10;
    v_segment_id INTEGER;
    v_total_count INTEGER;
    v_pos_count INTEGER;
    v_consensus_result INTEGER := NULL;
    v_detection_id BIGINT;
    v_status TEXT;
    v_species_id INTEGER;
    v_raw TEXT;
    v_threshold numeric;
    v_k numeric;
    v_yes_pts double precision;
    v_no_pts double precision;
    v_lead double precision;
BEGIN
    v_segment_id := COALESCE(NEW.segment_id, OLD.segment_id);

    -- Count ONLY meaningful votes (0/1); "unknown" (2) and NULL are excluded
    -- so they never move a segment toward consensus.
    SELECT COUNT(*) FILTER (WHERE verification_result IN (0, 1)),
           COUNT(*) FILTER (WHERE verification_result = 1)
    INTO v_total_count, v_pos_count
    FROM segment_verifications
    WHERE segment_id = v_segment_id;

    IF v_total_count >= 2 THEN
        IF (v_pos_count::decimal / v_total_count) >= consensus_threshold THEN
            v_consensus_result := 1;
        ELSIF (v_pos_count::decimal / v_total_count) <= (1 - consensus_threshold) THEN
            v_consensus_result := 0;
        END IF;
    END IF;

    -- Weighted condition (migration 0012): only for a segment not yet closed,
    -- only while weights exist and the mode is not switched to 'majority'.
    SELECT status, species_id INTO v_status, v_species_id
    FROM segments WHERE id = v_segment_id;

    IF v_consensus_result IS NOT NULL
       AND COALESCE(v_status, 'pending') NOT IN ('completed', 'archived')
       AND EXISTS (SELECT 1 FROM pam_verifier_weights)
       AND COALESCE((SELECT value FROM pam_settings WHERE key = 'consensus_mode'), 'weighted')
           <> 'majority' THEN

        SELECT value INTO v_raw FROM pam_settings WHERE key = 'weighted_consensus_threshold';
        v_threshold := CASE WHEN v_raw ~ '^\s*[0-9]+(\.[0-9]+)?\s*$'
                                 AND v_raw::numeric BETWEEN 1.0 AND 3.0
                            THEN v_raw::numeric ELSE c_threshold_default END;
        SELECT value INTO v_raw FROM pam_settings WHERE key = 'verifier_experience_k';
        v_k := CASE WHEN v_raw ~ '^\s*[0-9]+(\.[0-9]+)?\s*$'
                         AND v_raw::numeric BETWEEN 0 AND 100
                    THEN v_raw::numeric ELSE c_k_default END;

        SELECT COALESCE(SUM(x.w) FILTER (WHERE x.r = 1), 0),
               COALESCE(SUM(x.w) FILTER (WHERE x.r = 0), 0)
        INTO v_yes_pts, v_no_pts
        FROM (
            SELECT sv.verification_result AS r,
                   CASE WHEN w.n > 0 THEN w.confirmed::double precision / (w.n + v_k)
                        ELSE 0 END AS w
            FROM segment_verifications sv
            LEFT JOIN pam_verifier_weights w
                   ON w.user_id = sv.user_id AND w.species_id = v_species_id
            WHERE sv.segment_id = v_segment_id AND sv.verification_result IN (0, 1)
        ) x;

        v_lead := CASE WHEN v_consensus_result = 1 THEN v_yes_pts - v_no_pts
                       ELSE v_no_pts - v_yes_pts END;
        IF v_lead < v_threshold - 1e-9 THEN
            v_consensus_result := NULL;
        END IF;
    END IF;

    -- Update SEGMENTS stats + status. Never override a 'discarded' segment
    -- back to 'pending' (discard is a terminal state set by the app).
    UPDATE segments
    SET
        verification_count = v_total_count,
        positive_verifications = v_pos_count,
        status = CASE
            WHEN v_consensus_result IS NOT NULL THEN 'completed'
            WHEN status = 'discarded' THEN 'discarded'
            ELSE 'pending'
        END
    WHERE id = v_segment_id;

    -- detection_verification_map: keyed on the AUTHORITATIVE segments.detection_id
    -- (set at sample-upload / legacy backfill). No heuristic filename/datetime
    -- matching. If the segment has no detection link yet, there is nothing to map.
    SELECT detection_id INTO v_detection_id FROM segments WHERE id = v_segment_id;

    IF v_detection_id IS NOT NULL THEN
        INSERT INTO detection_verification_map
            (detection_id, segment_id, verification_result, positive_votes)
        VALUES
            (v_detection_id, v_segment_id, v_consensus_result, v_pos_count)
        ON CONFLICT (detection_id) DO UPDATE SET
            positive_votes = EXCLUDED.positive_votes,
            verification_result = EXCLUDED.verification_result,
            segment_id = EXCLUDED.segment_id;
    END IF;

    RETURN COALESCE(NEW, OLD);
END;
$function$;
