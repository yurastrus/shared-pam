-- SPDX-License-Identifier: AGPL-3.0-only
-- Frequency-band presets for spectrograms on the verification page (2026-12-17).
--
-- A preset is 1-3 frequency bands (Hz) shown as strips one above the other.
-- Every PAM verifier picks presets from a list; only an admin saves or deletes them.
-- Custom spectrograms are rendered on the fly (app/pam/spectro_view.py), nothing
-- else is stored. Without this table the page simply offers no presets.
--
-- Idempotent. Apply with scripts.init_pam_spectrogram_presets (dry run by default,
-- --apply). The seed rows go in only while the table is empty, so presets an admin
-- deleted do not come back on a re-run.

BEGIN;

CREATE TABLE IF NOT EXISTS pam_spectrogram_presets (
    id          serial PRIMARY KEY,
    name_uk     text NOT NULL UNIQUE,
    name_en     text,
    bands       jsonb NOT NULL,          -- [[low_hz, high_hz], ...], 1 to 3 items
    sort_order  smallint NOT NULL DEFAULT 100,
    created_by  text,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Seed: band sets of pam-utils/listening_sheet (Eurasian Pygmy Owl paper and later tasks).
INSERT INTO pam_spectrogram_presets (name_uk, name_en, bands, sort_order, created_by)
SELECT v.name_uk, v.name_en, v.bands::jsonb, v.sort_order, 'seed'
FROM (VALUES
    ('Огляд птахів: 0,2–10 кГц і два наближення', 'Bird overview: 0.2-10 kHz and two zooms',
     '[[200, 10000], [2500, 8000], [300, 2500]]', 10),
    ('Співочі птахи: 2–8 кГц', 'Songbirds: 2-8 kHz',
     '[[500, 11000], [2000, 8000]]', 20),
    ('Сичик горобиний: пісня', 'Eurasian Pygmy Owl: song',
     '[[500, 4000], [2400, 3300], [1100, 1800]]', 30),
    ('Сичик горобиний: самка, пташенята', 'Eurasian Pygmy Owl: female, begging',
     '[[500, 10000], [4500, 8000], [1100, 1800]]', 40),
    ('Великі сови: низькі крики', 'Large owls: low hoots',
     '[[150, 4000], [200, 1300]]', 50),
    ('Сплюшка', 'Eurasian Scops Owl',
     '[[300, 6000], [500, 1800]]', 60)
) AS v(name_uk, name_en, bands, sort_order)
WHERE NOT EXISTS (SELECT 1 FROM pam_spectrogram_presets);

COMMIT;
