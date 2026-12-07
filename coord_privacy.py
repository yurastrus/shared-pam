# SPDX-License-Identifier: AGPL-3.0-only
"""Blurred coordinates of PAM recorder locations (since 2026-12-07).

Why: a recorder's exact position shown on a public map is an invitation to
steal it. Every location therefore carries a second, shifted point,
``lat_public`` / ``lon_public``: the true point moved exactly
:data:`BLUR_DISTANCE_M` metres in a random direction.

The shifted point is **stored**, not computed per request, so it does not
jump between page loads (averaging many jittered answers would give the true
point back). A pam_db trigger (``pam_blur_location_coords``, created by
``scripts/init_coord_blur.py``) fills it on INSERT and draws a new one only
when the true coordinates change, so every write path is covered.

Who sees what:

* exact: an admin, and a person who **manages** an institution the location
  belongs to (``access.manage_institution_ids``). Public locations are no
  exception.
* shifted: everybody else, anonymous visitors and verifiers included.
* the DwC/GBIF data download is exact for the institutions the person may
  export from (analyst, manager) and shifted for other (public) locations,
  with coordinateUncertaintyInMeters raised by the distance.

Analytics that do not show coordinates (gap-analysis grid, co-occurrence
distances, sun times, weather) keep computing on the exact point.

Changing the distance: edit :data:`BLUR_DISTANCE_M`, then
``python -m scripts.init_coord_blur --apply --recompute``. Anyone who saved the
old shifted points can intersect the two circles, so do not change it back and
forth.

A copy of app/camera_traps/coord_privacy.py (submodules stay independent).
"""
from sqlalchemy import text

from . import access

#: Distance between the true and the shown point, metres. Baked into the
#: trigger function by scripts/init_coord_blur.py; rerun it after a change.
BLUR_DISTANCE_M = 100

#: Fallback when a shifted point is missing (trigger not installed yet, a test
#: database): round to 2 decimals, about 1 km. Never the exact point.
FALLBACK_DECIMALS = 2

TABLE = 'locations'
LAT, LON = 'lat', 'lon'
LAT_PUB, LON_PUB = 'lat_public', 'lon_public'
FUNCTION = 'pam_blur_location_coords'
TRIGGER = 'trg_pam_blur_location_coords'


def ddl_statements(distance_m=BLUR_DISTANCE_M):
    """SQL that adds the columns and (re)creates the trigger. Idempotent."""
    d = float(distance_m)
    if not 1 <= d <= 100000:
        raise ValueError('blur distance must be 1..100000 m')
    return [
        f'ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {LAT_PUB} REAL',
        f'ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {LON_PUB} REAL',
        _function_sql(d),
        f"COMMENT ON FUNCTION {FUNCTION}() IS 'blur distance {d:g} m'",
        f'DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}',
        f'CREATE TRIGGER {TRIGGER} BEFORE INSERT OR UPDATE ON {TABLE} '
        f'FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()',
    ]


def _function_sql(d):
    # A shifted column set to NULL (or a new row) gets a fresh point; a changed
    # true point gets a fresh one; any other UPDATE keeps the stored one.
    return f"""
CREATE OR REPLACE FUNCTION {FUNCTION}() RETURNS trigger AS $$
DECLARE
    bearing double precision;
BEGIN
    IF TG_OP = 'INSERT'
       OR NEW.{LAT} IS DISTINCT FROM OLD.{LAT}
       OR NEW.{LON} IS DISTINCT FROM OLD.{LON}
       OR NEW.{LAT_PUB} IS NULL OR NEW.{LON_PUB} IS NULL THEN
        IF NEW.{LAT} IS NULL OR NEW.{LON} IS NULL THEN
            NEW.{LAT_PUB} := NULL;
            NEW.{LON_PUB} := NULL;
        ELSE
            bearing := random() * 2 * pi();
            NEW.{LAT_PUB} := NEW.{LAT}::double precision + {d} * cos(bearing) / 111320.0;
            NEW.{LON_PUB} := NEW.{LON}::double precision + {d} * sin(bearing)
                / (111320.0 * cos(radians(NEW.{LAT}::double precision)));
        END IF;
    ELSE
        NEW.{LAT_PUB} := OLD.{LAT_PUB};
        NEW.{LON_PUB} := OLD.{LON_PUB};
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql"""


def fallback(lat, lon):
    if lat is None or lon is None:
        return None, None
    return round(float(lat), FALLBACK_DECIMALS), round(float(lon), FALLBACK_DECIMALS)


def shown(exact, lat, lon, lat_pub, lon_pub):
    """The (lat, lon) floats to send: exact or shifted. Never exact by accident."""
    if exact:
        return (None if lat is None else float(lat), None if lon is None else float(lon))
    if lat_pub is None or lon_pub is None:
        return fallback(lat, lon)
    return float(lat_pub), float(lon_pub)


class CoordView:
    """Decides, per location, whether ``user`` gets the exact point.

    Build one per request: ``CoordView(conn, current_user)`` (``conn`` = a
    pam_db connection). Pass ``institution_ids`` to use another list than the
    managed one (the data download passes the export institutions).
    """

    def __init__(self, conn, user, institution_ids=None):
        self._conn = conn
        self.all_exact = access.is_admin(user)
        self._inst_ids = (set(int(i) for i in institution_ids) if institution_ids is not None
                          else set(access.manage_institution_ids(user)))
        self._loc_ids = None

    @property
    def exact_location_ids(self):
        if self._loc_ids is None:
            if self.all_exact or not self._inst_ids:
                self._loc_ids = set()
            else:
                rows = self._conn.execute(text(
                    'SELECT location_id FROM location_institutions '
                    'WHERE institution_id = ANY(:ids)'), {'ids': sorted(self._inst_ids)})
                self._loc_ids = {r[0] for r in rows}
        return self._loc_ids

    def exact(self, location_id):
        return self.all_exact or location_id in self.exact_location_ids

    def point(self, location_id, lat, lon, lat_pub, lon_pub):
        return shown(self.exact(location_id), lat, lon, lat_pub, lon_pub)
