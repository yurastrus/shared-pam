# SPDX-License-Identifier: AGPL-3.0-only
"""How far a location's stored point may be from the camera.

Two columns on ``locations`` (pam_db), added by migration
``0017_coordinate_quality.sql`` (``scripts.init_coord_quality``):

* ``coordinate_uncertainty_m`` (integer, > 0): radius in metres around the
  stored point within which the camera stood. Darwin Core
  ``coordinateUncertaintyInMeters`` is taken from here. Every location that
  existed before the columns got 20 m, the value the exports always wrote.
* ``coordinate_category``: ``exact`` (the point was measured on site, GPS or a
  map) or ``territory_centroid`` (the recorder position is unknown; the point is
  the centre of the territory or of one of its parts). PAM has no form for
  centroids yet: every recorder was placed by GPS.

Analyses where the position matters (grid and kernel layers, land cover
around the point, distances between recorders) keep only locations for which
``is_precise`` / ``precise_sql`` holds. The rest (trends, diel activity,
seasons, institution totals) use every location, as before.

Rule: category ``exact`` AND uncertainty <= the limit. The limit is a fraction
of the spatial unit, not the unit itself: a centroid can sit far from the real
recorder even when its radius fits a cell. ``SPATIAL_MAX_UNCERTAINTY_M`` is a
quarter of the finest grid cell (1 km), so every existing location (20 m)
passes and every result stays as it was before the columns.

Copy of app/camera_traps/coord_quality.py (submodules stay independent).
"""

TABLE = 'locations'
UNCERTAINTY = 'coordinate_uncertainty_m'
CATEGORY = 'coordinate_category'

CATEGORY_EXACT = 'exact'
CATEGORY_CENTROID = 'territory_centroid'
CATEGORIES = (CATEGORY_EXACT, CATEGORY_CENTROID)

# What every location got when the columns were added (the old fixed export value).
LEGACY_UNCERTAINTY_M = 20
# A manual value above this is a typo (500 km covers any territory in the country).
MAX_UNCERTAINTY_M = 500_000

# The limit is cell / CELL_FRACTION.
CELL_FRACTION = 4
FINEST_CELL_M = 1000
SPATIAL_MAX_UNCERTAINTY_M = FINEST_CELL_M // CELL_FRACTION   # 250 m

# Choices offered on the forms: (key, uncertainty in m or None, label msgid).
# The labels are translated in the templates.
PRESETS = (
    ('phone', 20, 'Смартфон або побутовий GPS'),
    ('gps', 10, 'GPS-навігатор'),
    ('map', 50, 'Точка з карти чи супутникового знімка'),
    ('manual', None, 'Інше: ввести вручну'),
)


# Darwin Core georeferenceSources by category. The 'exact' text is the one the
# exports always wrote, so existing rows export byte for byte as before.
GEOREFERENCE_SOURCES = {
    CATEGORY_EXACT: 'GPS (smartphone)',
    CATEGORY_CENTROID: ('Territory centroid: point inside the protected-area boundary, '
                        'uncertainty is the distance to its farthest point'),
}


def georeference_source(category):
    return GEOREFERENCE_SOURCES.get(category or CATEGORY_EXACT, GEOREFERENCE_SOURCES[CATEGORY_EXACT])


def max_for_cell(cell_m):
    """Largest uncertainty a location may have to be placed in a cell of ``cell_m`` metres."""
    return max(1, int(cell_m) // CELL_FRACTION)


def is_precise(category, uncertainty, max_m=SPATIAL_MAX_UNCERTAINTY_M):
    """True when the point may be used where position matters.

    ``None`` (a row read before the columns existed) counts as the legacy
    value: exact, 20 m.
    """
    category = category or CATEGORY_EXACT
    uncertainty = LEGACY_UNCERTAINTY_M if uncertainty is None else uncertainty
    return category == CATEGORY_EXACT and int(uncertainty) <= int(max_m)


def precise_sql(alias='l', max_m=SPATIAL_MAX_UNCERTAINTY_M):
    """SQL predicate for ``is_precise`` on ``alias``. ``max_m`` is cast to int, never request text."""
    a = f'{alias}.' if alias else ''
    return (f"({a}{CATEGORY} = '{CATEGORY_EXACT}' "
            f"AND {a}{UNCERTAINTY} <= {int(max_m)})")


def parse_uncertainty(value):
    """Whole metres from a form value, or raise ValueError."""
    if value is None or str(value).strip() == '':
        raise ValueError('empty')
    text_value = str(value).strip().replace(',', '.')
    number = float(text_value)
    if number != int(number):
        raise ValueError('not whole')
    number = int(number)
    if not 1 <= number <= MAX_UNCERTAINTY_M:
        raise ValueError('out of range')
    return number


def ddl_statements():
    """Idempotent DDL for pam_db: the two columns and their checks (as migration 0017)."""
    return [
        f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {UNCERTAINTY} integer "
        f"NOT NULL DEFAULT {LEGACY_UNCERTAINTY_M}",
        f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {CATEGORY} text "
        f"NOT NULL DEFAULT '{CATEGORY_EXACT}'",
        _check_sql('locations_coordinate_uncertainty_check', f'{UNCERTAINTY} > 0'),
        _check_sql('locations_coordinate_category_check',
                   f"{CATEGORY} IN ({', '.join(repr(c) for c in CATEGORIES)})"),
    ]


def _check_sql(name, condition):
    return f"""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{name}') THEN
                ALTER TABLE {TABLE} ADD CONSTRAINT {name} CHECK ({condition});
            END IF;
        END $$
    """
