-- SPDX-License-Identifier: AGPL-3.0-only
-- Coordinate quality of each PAM location (2026-12-17), see coord_quality.py.
--
-- coordinate_uncertainty_m: radius in metres around the stored point within which
-- the recorder stood (Darwin Core coordinateUncertaintyInMeters). Every existing
-- location gets 20 m, the value the DwC export always wrote.
-- coordinate_category: 'exact' (measured on site) or 'territory_centroid' (position
-- unknown, the centre of the territory). Spatial analyses keep only exact points.
--
-- Idempotent. Adding a column with a constant default is a catalogue change in
-- PostgreSQL 11+, no table rewrite. Apply BEFORE the code:
-- scripts.init_coord_quality (dry run by default, --apply); it runs the same
-- statements as coord_quality.ddl_statements().

BEGIN;

ALTER TABLE locations
    ADD COLUMN IF NOT EXISTS coordinate_uncertainty_m integer NOT NULL DEFAULT 20;
ALTER TABLE locations
    ADD COLUMN IF NOT EXISTS coordinate_category text NOT NULL DEFAULT 'exact';

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'locations_coordinate_uncertainty_check') THEN
        ALTER TABLE locations ADD CONSTRAINT locations_coordinate_uncertainty_check
            CHECK (coordinate_uncertainty_m > 0);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'locations_coordinate_category_check') THEN
        ALTER TABLE locations ADD CONSTRAINT locations_coordinate_category_check
            CHECK (coordinate_category IN ('exact', 'territory_centroid'));
    END IF;
END $$;

COMMIT;
