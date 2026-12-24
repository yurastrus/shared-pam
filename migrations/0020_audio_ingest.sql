-- SPDX-License-Identifier: AGPL-3.0-only
-- Migration 0020: server-side processing of PAM audio (2026-12-24).
--
-- audio_uploads: the queue. One row per FLAC file the admin uploaded from the
--   browser; the BirdNET worker takes 'queued' rows one at a time. recorded_at
--   comes from the file name (naive, stored like recordings.datetime_start).
--   (location_id, recorded_at) is unique, so a file can be uploaded once.
-- sha256 is taken while the file is received; the sync client compares it.
-- audio_below_threshold_detections: the random share of detections that fell
--   below species.audio_min_confidence, kept so the threshold itself can be
--   checked later. A separate table on purpose: every reader of `detections`
--   counts all its rows, and these must never be counted as real detections.
-- Idempotent. Apply BEFORE the code.

BEGIN;

CREATE TABLE IF NOT EXISTS audio_uploads (
    id              serial PRIMARY KEY,
    original_name   text NOT NULL,
    stored_name     text NOT NULL UNIQUE,
    location_id     integer NOT NULL REFERENCES locations(location_id),
    recorded_at     timestamptz NOT NULL,
    duration_s      real,
    sample_rate     integer,
    channels        smallint,
    size_bytes      bigint NOT NULL,
    status          varchar(12) NOT NULL DEFAULT 'queued',
    error           text,
    attempts        integer NOT NULL DEFAULT 0,
    uploaded_by     integer,
    uploaded_at     timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    finished_at     timestamptz,
    recording_id    integer,
    detections_stored        integer,
    detections_below_stored  integer,
    sha256          char(64),
    cut_at          timestamptz,     -- segments for verification were cut (retention may now delete the file)
    segments_cut    integer,
    deleted_at      timestamptz,     -- the file left the server (synced, expired, or replaced early by space)
    synced_at       timestamptz,     -- the owner's computer confirmed a verified copy
    CONSTRAINT ck_audio_uploads_status
        CHECK (status IN ('queued', 'processing', 'done', 'failed')),
    CONSTRAINT uq_audio_uploads_location_time UNIQUE (location_id, recorded_at)
);

CREATE INDEX IF NOT EXISTS idx_audio_uploads_status ON audio_uploads (status, id);

CREATE TABLE IF NOT EXISTS audio_below_threshold_detections (
    recording_id  integer NOT NULL,
    species_id    integer NOT NULL,
    start_s       real NOT NULL,
    end_s         real NOT NULL,
    confidence    real,
    PRIMARY KEY (recording_id, species_id, start_s, end_s)
);

COMMIT;
