-- SPDX-License-Identifier: AGPL-3.0-only
-- Soundscape indices (Beta, 2026-12-15): per-recording spectral indices computed outside biomon
-- (repo `soundscape`, loaded by its `load` command) and charts on /<lang>/pam/soundscape.
-- Idempotent. Apply BEFORE the code: scripts.init_pam_soundscape (dry run by default, --apply).
--
--   * Extensible without DDL: quantities are rows in soundscape_indices; values are packed
--     vectors keyed by index_id. New index / algorithm version / chart kind = new rows.
--   * One soundscape_values row per (location, index, day) holds that day's vectors for all
--     recordings, aligned with the arrays of soundscape_days.
--   * Any sample rate: bands of band_hz from 0 Hz to each file's Nyquist; lengths in n_bands.
--   * Means + counts everywhere, so any subset merges exactly (soundscape_indices.combine).
--   * Times are the recorder's local clock (as in the file names).

BEGIN;

CREATE TABLE IF NOT EXISTS soundscape_feature_sets (
    feature_set_id  smallint PRIMARY KEY,
    code            text NOT NULL UNIQUE,
    band_hz         real NOT NULL,
    params          jsonb NOT NULL,
    note            text,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- storage: u1 (uint8), u2 (uint16 LE), f4 (float32 LE); value = value_offset + value_scale * q,
-- q = 255 / 65535 means missing. combine: how subset means merge.
CREATE TABLE IF NOT EXISTS soundscape_indices (
    index_id        smallint PRIMARY KEY,
    feature_set_id  smallint NOT NULL REFERENCES soundscape_feature_sets,
    code            text NOT NULL,
    kind            text NOT NULL CHECK (kind IN ('spectral', 'scalar')),
    storage         text NOT NULL CHECK (storage IN ('u1', 'u2', 'f4')),
    value_scale     real NOT NULL DEFAULT 1,
    value_offset    real NOT NULL DEFAULT 0,
    unit            text,
    combine         text NOT NULL DEFAULT 'mean' CHECK (combine IN ('mean', 'power_mean', 'max')),
    title_uk        text,
    title_en        text,
    description     text,
    UNIQUE (feature_set_id, code)
);

CREATE TABLE IF NOT EXISTS soundscape_days (
    feature_set_id  smallint NOT NULL REFERENCES soundscape_feature_sets,
    location_id     integer  NOT NULL REFERENCES locations(location_id) ON DELETE CASCADE,
    day             date     NOT NULL,
    n_rec           smallint NOT NULL,
    minute_of_day   smallint[] NOT NULL,
    seconds         smallint[] NOT NULL,
    n_bands         smallint[] NOT NULL,
    flags           smallint[] NOT NULL,   -- bit 0 rain, 1 wind, 2 clipping, 3 excluded by hand
    recording_ids   integer[],
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (feature_set_id, location_id, day)
);

CREATE TABLE IF NOT EXISTS soundscape_values (
    location_id     integer  NOT NULL,
    index_id        smallint NOT NULL REFERENCES soundscape_indices,
    day             date     NOT NULL,
    v               bytea    NOT NULL,
    PRIMARY KEY (location_id, index_id, day)
);

-- kind 'month_hour': period_start = 1st of month, 24 slots; kind 'day': 1 slot. v = slots x n_bands.
CREATE TABLE IF NOT EXISTS soundscape_aggregates (
    kind            text     NOT NULL,
    index_id        smallint NOT NULL REFERENCES soundscape_indices,
    period_start    date     NOT NULL,
    location_id     integer  NOT NULL,
    n_bands         smallint NOT NULL,
    n               integer[] NOT NULL,
    v               bytea    NOT NULL,
    computed_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, index_id, period_start, location_id)
);
CREATE INDEX IF NOT EXISTS soundscape_aggregates_loc ON soundscape_aggregates (location_id, kind, period_start);

COMMIT;

-- lz4 compresses packed vectors faster than the default pglz; skipped if the server lacks it.
DO $$
BEGIN
    ALTER TABLE soundscape_values ALTER COLUMN v SET COMPRESSION lz4;
    ALTER TABLE soundscape_aggregates ALTER COLUMN v SET COMPRESSION lz4;
EXCEPTION WHEN feature_not_supported OR invalid_parameter_value THEN
    RAISE NOTICE 'lz4 not available, default compression kept';
END $$;
