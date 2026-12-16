-- SPDX-License-Identifier: AGPL-3.0-only
-- Ecoregion of each PAM location (2026-12-16).
--
-- Until now an ecoregion was `institutions.ecoregion_uk` in the HOST database and a
-- location inherited it through location_institutions. That is wrong for a project
-- that works in several regions (a volunteer project in Roztochia and Male Polissia
-- put every recorder in Roztochia). Where a recorder stands is a property of the
-- location; who owns it stays with the institution and keeps deciding access.
--
-- Idempotent. Apply BEFORE the code: scripts.init_pam_location_ecoregions
-- (dry run by default, --apply), which also fills locations.ecoregion_code from
-- the institutions once (only where it is still NULL).

BEGIN;

CREATE TABLE IF NOT EXISTS ecoregions (
    code        text PRIMARY KEY,
    name_uk     text NOT NULL UNIQUE,
    name_en     text,
    sort_order  smallint NOT NULL DEFAULT 100
);

INSERT INTO ecoregions (code, name_uk, name_en, sort_order) VALUES
    ('roztochia',     'Розточчя',     'Roztochia',     10),
    ('male_polissia', 'Мале Полісся', 'Male Polissia', 20),
    ('polissia',      'Полісся',      'Polissia',      30),
    ('carpathians',   'Карпати',      'Carpathians',   40),
    ('steppe',        'Степ',         'Steppe',        50)
ON CONFLICT (code) DO NOTHING;

ALTER TABLE locations
    ADD COLUMN IF NOT EXISTS ecoregion_code text
    REFERENCES ecoregions (code) ON UPDATE CASCADE;

CREATE INDEX IF NOT EXISTS idx_locations_ecoregion ON locations (ecoregion_code);

COMMIT;
