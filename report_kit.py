# SPDX-License-Identifier: AGPL-3.0-only
"""Module-independent parts of the downloadable report (Beta).

Everything here knows nothing about acoustic data: territory boundaries, KML,
maps on an OpenStreetMap basemap, DOCX helpers and the background job store.
The camera-trap module keeps its own copy (shared-ct ``report_kit.py``); the copies
are independent on purpose and may diverge.

Boundaries
----------
The territory of a report is drawn from the ``geodata`` database when the host
has one (``GEODATA_DATABASE_URI``), in this order:

1. partner protected areas: ``carpathiansua``, ``polissiaua``, ``polissiaby``
   (table ``pa_partners``) and the Roztochia boundaries;
2. the national register (``baselayers.wdpa_ua_based_on_DZK_23102025``),
   searched by name. Less precise, so it only comes after the partner layers.

A host without that database (another installation of the module) simply does
not offer the list: ``geodata_available()`` is False and the page falls back to
a KML upload or to "no boundary" (map extent from the locations).

Maps
----
Web Mercator, OSM raster tiles fetched at generation time and cached on disk
(the OSM tile policy asks for caching and an identifying User-Agent). No
network: a plain white background, the report still builds. Matplotlib is used
through ``Figure`` objects, never ``pyplot``: reports are built in background
threads and pyplot's global state is not thread-safe.
"""
import io
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
import uuid
import zipfile
from difflib import SequenceMatcher
from xml.etree import ElementTree as ET

log = logging.getLogger(__name__)

# ─── Boundaries in geodata ────────────────────────────────────────────────────

# (key, schema, table, name columns, label). Identifiers come from here only,
# never from the request.
PARTNER_LAYERS = (
    ('carpathiansua', 'carpathiansua', 'pa_partners', 'Карпати (UA)', 'Carpathians (UA)'),
    ('polissiaua', 'polissiaua', 'pa_partners', 'Полісся (UA)', 'Polissia (UA)'),
    ('polissiaby', 'polissiaby', 'pa_partners', 'Полісся (BY)', 'Polissia (BY)'),
)
# Single-feature boundary tables without a partner layer.
EXTRA_LAYERS = (
    ('roztochya_rsnr', 'roztochya', 'boundary_rsnr', 'ПЗ «Розточчя»', 'Roztochya SNR'),
    ('roztochya_ynnp', 'roztochya', 'boundary_ynnp', 'Яворівський НПП', 'Yavorivskyi NNP'),
)
DZK_SCHEMA, DZK_TABLE = 'baselayers', 'wdpa_ua_based_on_DZK_23102025'

GEODATA_CHECK_TTL_SECONDS = 300
DZK_SEARCH_LIMIT = 30
PREVIEW_TOLERANCE_DEG = 0.0005

_geo_engine = None
_geo_engine_uri = None
_geo_lock = threading.Lock()
_geo_check = {'at': 0.0, 'ok': False}


def _geodata_uri(app):
    return (app.config.get('GEODATA_DATABASE_URI') or '').strip() or None


def _engine(app):
    global _geo_engine, _geo_engine_uri
    uri = _geodata_uri(app)
    if not uri:
        return None
    with _geo_lock:
        if _geo_engine is None or _geo_engine_uri != uri:
            from sqlalchemy import create_engine
            _geo_engine = create_engine(uri, pool_size=2, max_overflow=2, pool_recycle=300,
                                        pool_pre_ping=True, connect_args={'connect_timeout': 5})
            _geo_engine_uri = uri
    return _geo_engine


def docx_available():
    """True when python-docx is installed; without it the report page is shown but disabled."""
    try:
        import docx  # noqa: F401
        return True
    except ImportError:
        return False


def geodata_available(app):
    """True when the geodata database is configured, reachable and has a boundary layer."""
    now = time.monotonic()
    if now - _geo_check['at'] < GEODATA_CHECK_TTL_SECONDS:
        return _geo_check['ok']
    ok = False
    engine = _engine(app)
    if engine is not None:
        try:
            from sqlalchemy import text
            with engine.connect() as conn:
                ok = bool(conn.execute(text("""
                    SELECT COUNT(*) FROM geometry_columns
                    WHERE (f_table_schema, f_table_name) IN
                          (('carpathiansua','pa_partners'), ('polissiaua','pa_partners'),
                           ('polissiaby','pa_partners'), ('roztochya','boundary_rsnr'),
                           ('baselayers', :dzk))
                """), {'dzk': DZK_TABLE}).scalar())
        except Exception as exc:  # unreachable, no PostGIS, no rights: no list
            log.info("geodata not available for reports: %s", exc)
            ok = False
    _geo_check.update(at=now, ok=ok)
    return ok


def _existing_tables(conn):
    from sqlalchemy import text
    rows = conn.execute(text("SELECT f_table_schema, f_table_name FROM geometry_columns")).fetchall()
    return {(s, t) for s, t in rows}


def normalize_name(value):
    """Lower-case ASCII-ish key for matching institution and park names."""
    value = unicodedata.normalize('NFKD', value or '').encode('ascii', 'ignore').decode()
    value = value.lower()
    for word in ('national nature park', 'nature reserve', 'strict nature reserve', 'nnp', 'snr',
                 'np', 'nr', 'br', 'rlp', 'rebr', 'lr', 'project'):
        value = re.sub(rf'\b{word}\b', ' ', value)
    return re.sub(r'[^a-z]+', '', value)


def _full_key(value):
    value = unicodedata.normalize('NFKD', value or '').encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z]+', '', value.lower())


def list_boundaries(app, lang='uk'):
    """Groups of selectable boundaries: [{'label', 'items': [{'ref', 'name', 'name_en'}]}]."""
    engine = _engine(app)
    if engine is None or not geodata_available(app):
        return []
    from sqlalchemy import text
    groups = []
    with engine.connect() as conn:
        tables = _existing_tables(conn)
        for key, schema, table, label_uk, label_en in PARTNER_LAYERS:
            if (schema, table) not in tables:
                continue
            rows = conn.execute(text(
                f'SELECT id, name_ua, name_en FROM "{schema}"."{table}" ORDER BY name_ua')).fetchall()
            items = [{'ref': f'partner:{key}:{r.id}', 'name': r.name_ua or r.name_en,
                      'name_en': r.name_en or r.name_ua} for r in rows]
            if items:
                groups.append({'label': label_en if lang == 'en' else label_uk, 'items': items})
        extra = []
        for key, schema, table, label_uk, label_en in EXTRA_LAYERS:
            if (schema, table) in tables:
                extra.append({'ref': f'extra:{key}', 'name': label_uk, 'name_en': label_en})
        if extra:
            groups.append({'label': 'Розточчя' if lang != 'en' else 'Roztochia', 'items': extra})
    return groups


def suggest_boundary(groups, institution_names):
    """Ref of the partner boundary whose name best matches the institution, or None."""
    keys = [(normalize_name(n), _full_key(n)) for n in institution_names if n]
    keys = [k for k in keys if k[0]]
    if not keys:
        return None
    best, best_score = None, 0.0
    for group in groups:
        for item in group['items']:
            for cand in (item.get('name_en'), item.get('name')):
                ck = normalize_name(cand)
                if not ck:
                    continue
                for k, full in keys:
                    if ck == k:
                        score = 1.0
                    elif min(len(ck), len(k)) >= 5 and (ck.startswith(k) or k.startswith(ck)):
                        score = 0.9   # "Yavoriv" for "Yavorivskyi"
                    else:
                        score = SequenceMatcher(None, ck, k).ratio()
                    # Tie-break on the designation the key drops: "Carpathian NNP"
                    # must beat "Carpathian BR" for the national park.
                    score += 0.01 * SequenceMatcher(None, _full_key(cand), full).ratio()
                    if score > best_score:
                        best, best_score = item['ref'], score
    return best if best_score >= 0.85 else None


def search_dzk(app, query, limit=DZK_SEARCH_LIMIT):
    """Protected areas of the national register whose name contains ``query``."""
    query = (query or '').strip()
    engine = _engine(app)
    if len(query) < 2 or engine is None or not geodata_available(app):
        return []
    from sqlalchemy import text
    with engine.connect() as conn:
        if (DZK_SCHEMA, DZK_TABLE) not in _existing_tables(conn):
            return []
        rows = conn.execute(text(f"""
            SELECT id, name, orig_name, desig, gis_area
            FROM "{DZK_SCHEMA}"."{DZK_TABLE}"
            WHERE name ILIKE :q OR orig_name ILIKE :q
            ORDER BY gis_area DESC NULLS LAST
            LIMIT :lim
        """), {'q': f'%{query}%', 'lim': int(limit)}).fetchall()
    out = []
    for r in rows:
        name = r.orig_name or r.name
        extra = ', '.join(x for x in (r.desig,) if x)
        area = f'{r.gis_area:.1f} km²' if r.gis_area else ''
        out.append({'ref': f'dzk:{r.id}', 'name': name,
                    'detail': ' · '.join(x for x in (extra, area) if x)})
    return out


def _parse_ref(ref):
    """(schema, table, id or None) for a boundary ref, or None if unknown."""
    parts = (ref or '').split(':')
    if len(parts) == 3 and parts[0] == 'partner':
        for key, schema, table, *_ in PARTNER_LAYERS:
            if key == parts[1] and parts[2].isdigit():
                return schema, table, int(parts[2])
    if len(parts) == 2 and parts[0] == 'extra':
        for key, schema, table, *_ in EXTRA_LAYERS:
            if key == parts[1]:
                return schema, table, None
    if len(parts) == 2 and parts[0] == 'dzk' and parts[1].isdigit():
        return DZK_SCHEMA, DZK_TABLE, int(parts[1])
    return None


def clean_polygons(geom):
    """Valid (Multi)Polygon from any geometry, or None.

    GeoJSON rounding can leave a sliver ring or a self-touching vertex even in
    a shape PostGIS called valid (Uzhanskyi NNP, Pushcha Radzivila NNP), and
    point-in-polygon tests on an invalid shape are unreliable.
    """
    from shapely.geometry import MultiPolygon, Polygon
    from shapely.ops import unary_union
    from shapely.validation import make_valid
    if geom is None or geom.is_empty:
        return None
    if not geom.is_valid:
        geom = make_valid(geom)
    parts = [g for g in getattr(geom, 'geoms', [geom]) if isinstance(g, (Polygon, MultiPolygon))]
    if not parts:
        return None
    geom = unary_union(parts)
    return None if geom.is_empty else geom


def load_boundary(app, ref, simplify=None):
    """(shapely geometry in WGS84, name) for a boundary ref, or (None, None)."""
    parsed = _parse_ref(ref)
    engine = _engine(app)
    if parsed is None or engine is None:
        return None, None
    schema, table, fid = parsed
    from shapely.geometry import shape
    from sqlalchemy import text
    # Simplify first, then repair: simplifying a repaired shape can break it
    # again (Nobelskyi NNP did, inside ST_Union).
    geom_sql = 'ST_Force2D(ST_Transform(geom, 4326))'
    if simplify:
        geom_sql = f'ST_SimplifyPreserveTopology({geom_sql}, :tol)'
    geom_sql = f'ST_CollectionExtract(ST_MakeValid({geom_sql}), 3)'
    # id is integer in some layers and text in others (carpathiansua), so compare as text.
    where = 'WHERE id::text = :fid' if fid is not None else ''
    name_col = {'pa_partners': 'name_ua', DZK_TABLE: 'COALESCE(orig_name, name)'}.get(table, 'NULL')
    with engine.connect() as conn:
        row = conn.execute(text(f"""
            SELECT ST_AsGeoJSON(ST_CollectionExtract(ST_MakeValid(ST_Union({geom_sql})), 3)) AS gj,
                   MAX({name_col}) AS name
            FROM "{schema}"."{table}" {where}
        """), {'fid': None if fid is None else str(fid), 'tol': simplify or 0}).first()
    if row is None or not row.gj:
        return None, None
    geom = clean_polygons(shape(json.loads(row.gj)))
    if geom is None:
        return None, None
    name = row.name
    if name is None:
        for key, s, t, label_uk, _label_en in EXTRA_LAYERS:
            if (s, t) == (schema, table):
                name = label_uk
    return geom, name


# ─── KML / KMZ upload ─────────────────────────────────────────────────────────

MAX_KML_BYTES = 10 * 1024 * 1024
KML_NS = '{http://www.opengis.net/kml/2.2}'


class BoundaryFileError(ValueError):
    """The uploaded file holds no usable polygon."""


def _parse_coords(text_value):
    pts = []
    for chunk in (text_value or '').split():
        parts = chunk.split(',')
        if len(parts) >= 2:
            try:
                pts.append((float(parts[0]), float(parts[1])))
            except ValueError:
                continue
    return pts


def parse_kml(data):
    """Polygon union (WGS84) from KML or KMZ bytes. Raises BoundaryFileError."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    if not data:
        raise BoundaryFileError('empty file')
    if len(data) > MAX_KML_BYTES:
        raise BoundaryFileError('file too large')
    if data[:2] == b'PK':
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith('.kml')]
                if not names:
                    raise BoundaryFileError('no KML inside KMZ')
                info = zf.getinfo(names[0])
                if info.file_size > MAX_KML_BYTES:
                    raise BoundaryFileError('file too large')
                data = zf.read(names[0])
        except zipfile.BadZipFile as exc:
            raise BoundaryFileError('broken KMZ') from exc
    # No DTDs or entities: KML never needs them, and refusing them keeps the
    # standard-library parser safe from entity expansion.
    head = data[:4096].upper()
    if b'<!DOCTYPE' in head or b'<!ENTITY' in data.upper():
        raise BoundaryFileError('DTD not allowed')
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise BoundaryFileError('not a KML file') from exc

    polys = []
    for poly in root.iter():
        if not poly.tag.endswith('Polygon'):
            continue
        outer, holes = None, []
        for child in poly.iter():
            tag = child.tag.rsplit('}', 1)[-1]
            if tag in ('outerBoundaryIs', 'innerBoundaryIs'):
                coords_el = next((c for c in child.iter() if c.tag.endswith('coordinates')), None)
                ring = _parse_coords(coords_el.text if coords_el is not None else '')
                if len(ring) >= 3:
                    if tag == 'outerBoundaryIs':
                        outer = ring
                    else:
                        holes.append(ring)
        if outer:
            p = Polygon(outer, holes).buffer(0)
            if not p.is_empty:
                polys.append(p)
    if not polys:
        raise BoundaryFileError('no polygons')
    geom = clean_polygons(unary_union(polys))
    if geom is None:
        raise BoundaryFileError('no polygons')
    minx, miny, maxx, maxy = geom.bounds
    if not (-180 <= minx <= 180 and -90 <= miny <= 90 and -180 <= maxx <= 180 and -90 <= maxy <= 90):
        raise BoundaryFileError('coordinates are not longitude/latitude')
    return geom


def geometry_to_geojson(geom):
    from shapely.geometry import mapping
    return json.loads(json.dumps(mapping(geom)))


def geometry_from_geojson(obj):
    from shapely.geometry import shape
    return shape(obj) if obj else None


# ─── Map extent and basemap ───────────────────────────────────────────────────

WEB_MERCATOR_HALF = 20037508.342789244
TILE_URL = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png'
TILE_SIZE = 256
TILE_TIMEOUT_S = 10
TILE_CACHE_DAYS = 30
MAX_TILES = 64
MAP_TARGET_PX = 1400
EXTENT_BUFFER = 0.12        # fraction of the larger side added around the content
MIN_EXTENT_M = 3000          # never zoom closer than 3 km across
OSM_ATTRIBUTION = '© OpenStreetMap contributors'


def to_mercator(lon, lat):
    x = lon * WEB_MERCATOR_HALF / 180.0
    lat = max(min(lat, 85.0511), -85.0511)
    y = math.log(math.tan((90 + lat) * math.pi / 360.0)) * WEB_MERCATOR_HALF / math.pi
    return x, y


def geom_to_mercator(geom):
    from shapely.ops import transform
    return transform(lambda x, y, z=None: _vec_mercator(x, y), geom)


def _vec_mercator(xs, ys):
    import numpy as np
    xs = np.asarray(xs, dtype=float)
    ys = np.clip(np.asarray(ys, dtype=float), -85.0511, 85.0511)
    return (xs * WEB_MERCATOR_HALF / 180.0,
            np.log(np.tan((90 + ys) * np.pi / 360.0)) * WEB_MERCATOR_HALF / np.pi)


def map_extent(boundary=None, points=(), buffer=EXTENT_BUFFER, aspect=None):
    """(xmin, xmax, ymin, ymax) in Web Mercator.

    The boundary, when there is one, decides the frame and sits in the middle;
    points outside it do not stretch the map (they would push the territory
    into a corner). Without a boundary the points decide.
    """
    if boundary is not None and not boundary.is_empty:
        xmin, ymin, xmax, ymax = geom_to_mercator(boundary).bounds
    else:
        merc = [to_mercator(lon, lat) for lon, lat in points]
        if not merc:
            x, y = to_mercator(31.0, 49.0)
            return x - 6e5, x + 6e5, y - 4e5, y + 4e5
        xs, ys = zip(*merc)
        xmin, xmax, ymin, ymax = min(xs), max(xs), min(ys), max(ys)
    w, h = max(xmax - xmin, MIN_EXTENT_M), max(ymax - ymin, MIN_EXTENT_M)
    cx, cy = (xmin + xmax) / 2, (ymin + ymax) / 2
    pad = max(w, h) * buffer
    w, h = w + 2 * pad, h + 2 * pad
    if aspect:  # width / height of the figure
        if w / h < aspect:
            w = h * aspect
        else:
            h = w / aspect
    return cx - w / 2, cx + w / 2, cy - h / 2, cy + h / 2


def _zoom_for(extent, target_px=MAP_TARGET_PX):
    width_m = extent[1] - extent[0]
    for z in range(18, 0, -1):
        m_per_px = 2 * WEB_MERCATOR_HALF / (TILE_SIZE * 2 ** z)
        if width_m / m_per_px <= target_px * 1.2:
            return z
    return 1


def _tile_bounds(x, y, z):
    n = 2 ** z
    size = 2 * WEB_MERCATOR_HALF / n
    xmin = -WEB_MERCATOR_HALF + x * size
    ymax = WEB_MERCATOR_HALF - y * size
    return xmin, xmin + size, ymax - size, ymax


class TileFetcher:
    """OSM tiles with a disk cache. One instance per report job."""

    def __init__(self, cache_dir, user_agent, enabled=True):
        self.cache_dir = cache_dir
        self.user_agent = user_agent
        self.enabled = enabled
        self.failed = False
        self._mem = {}

    def _path(self, z, x, y):
        return os.path.join(self.cache_dir, str(z), str(x), f'{y}.png')

    def get(self, z, x, y):
        key = (z, x, y)
        if key in self._mem:
            return self._mem[key]
        img = None
        path = self._path(z, x, y)
        try:
            if os.path.exists(path) and time.time() - os.path.getmtime(path) < TILE_CACHE_DAYS * 86400:
                with open(path, 'rb') as fh:
                    img = fh.read()
        except OSError:
            img = None
        if img is None and self.enabled and not self.failed:
            try:
                import requests
                resp = requests.get(TILE_URL.format(z=z, x=x, y=y), timeout=TILE_TIMEOUT_S,
                                    headers={'User-Agent': self.user_agent})
                if resp.status_code == 200 and resp.content[:4] == b'\x89PNG':
                    img = resp.content
                    try:
                        os.makedirs(os.path.dirname(path), exist_ok=True)
                        with open(path, 'wb') as fh:
                            fh.write(img)
                    except OSError:
                        pass
                else:
                    log.info("OSM tile %s/%s/%s: HTTP %s", z, x, y, resp.status_code)
            except Exception as exc:  # offline: stop trying for this job
                log.info("OSM tiles unavailable: %s", exc)
                self.failed = True
        self._mem[key] = img
        return img

    def mosaic(self, extent):
        """(RGB array, extent of the array) covering ``extent``, or (None, None)."""
        import numpy as np
        from PIL import Image
        z = _zoom_for(extent)
        n = 2 ** z
        size = 2 * WEB_MERCATOR_HALF / n
        x0 = int((extent[0] + WEB_MERCATOR_HALF) // size)
        x1 = int((extent[1] + WEB_MERCATOR_HALF) // size)
        y0 = int((WEB_MERCATOR_HALF - extent[3]) // size)
        y1 = int((WEB_MERCATOR_HALF - extent[2]) // size)
        while (x1 - x0 + 1) * (y1 - y0 + 1) > MAX_TILES and z > 1:
            z -= 1
            n = 2 ** z
            size = 2 * WEB_MERCATOR_HALF / n
            x0 = int((extent[0] + WEB_MERCATOR_HALF) // size)
            x1 = int((extent[1] + WEB_MERCATOR_HALF) // size)
            y0 = int((WEB_MERCATOR_HALF - extent[3]) // size)
            y1 = int((WEB_MERCATOR_HALF - extent[2]) // size)
        x0, y0 = max(x0, 0), max(y0, 0)
        x1, y1 = min(x1, n - 1), min(y1, n - 1)
        canvas = Image.new('RGB', ((x1 - x0 + 1) * TILE_SIZE, (y1 - y0 + 1) * TILE_SIZE), 'white')
        got = 0
        for tx in range(x0, x1 + 1):
            for ty in range(y0, y1 + 1):
                raw = self.get(z, tx, ty)
                if not raw:
                    continue
                try:
                    tile = Image.open(io.BytesIO(raw)).convert('RGB')
                except Exception:
                    continue
                canvas.paste(tile, ((tx - x0) * TILE_SIZE, (ty - y0) * TILE_SIZE))
                got += 1
        if not got:
            return None, None
        left = _tile_bounds(x0, y0, z)
        right = _tile_bounds(x1, y1, z)
        return np.asarray(canvas), (left[0], right[1], right[2], left[3])


def _nice_scale_length(width_m):
    target = width_m / 5
    for step in (100, 200, 250, 500, 1000, 2000, 2500, 5000, 10000, 20000, 25000, 50000, 100000):
        if step >= target:
            return step
    return 100000


def draw_map(ax, extent, tiles=None, boundary=None, units=('m', 'km')):
    """Basemap, boundary, scale bar and attribution on a Matplotlib axes."""
    ax.set_xlim(extent[0], extent[1])
    ax.set_ylim(extent[2], extent[3])
    ax.set_aspect('equal')
    ax.set_xticks([])
    ax.set_yticks([])
    if tiles is not None:
        img, img_extent = tiles.mosaic(extent)
        if img is not None:
            ax.imshow(img, extent=img_extent, interpolation='bilinear', zorder=0, alpha=0.85)
    if boundary is not None and not boundary.is_empty:
        merc = geom_to_mercator(boundary)
        polys = getattr(merc, 'geoms', [merc])
        for poly in polys:
            if poly.geom_type != 'Polygon':
                continue
            xs, ys = poly.exterior.xy
            ax.fill(xs, ys, facecolor='#2e7d32', alpha=0.08, edgecolor='none', zorder=1)
            ax.plot(xs, ys, color='#1b5e20', linewidth=1.6, zorder=2)
            for ring in poly.interiors:
                xs, ys = ring.xy
                ax.plot(xs, ys, color='#1b5e20', linewidth=1.0, zorder=2)
    # Scale bar: true length at the map's centre latitude.
    cy = (extent[2] + extent[3]) / 2
    lat = math.degrees(2 * math.atan(math.exp(cy * math.pi / WEB_MERCATOR_HALF)) - math.pi / 2)
    k = 1 / math.cos(math.radians(lat))
    width_true = (extent[1] - extent[0]) / k
    length = _nice_scale_length(width_true)
    x0 = extent[0] + (extent[1] - extent[0]) * 0.04
    y0 = extent[2] + (extent[3] - extent[2]) * 0.04
    ax.plot([x0, x0 + length * k], [y0, y0], color='black', linewidth=3, zorder=6,
            solid_capstyle='butt')
    label = f'{length // 1000} {units[1]}' if length >= 1000 else f'{length} {units[0]}'
    ax.text(x0 + length * k / 2, y0 + (extent[3] - extent[2]) * 0.012, label, ha='center',
            va='bottom', fontsize=7, zorder=6,
            bbox=dict(facecolor='white', alpha=0.7, edgecolor='none', pad=1))
    ax.text(0.995, 0.005, OSM_ATTRIBUTION, transform=ax.transAxes, ha='right', va='bottom',
            fontsize=5.5, color='#333', zorder=6,
            bbox=dict(facecolor='white', alpha=0.7, edgecolor='none', pad=1))
    # North arrow.
    ax.annotate('N', xy=(0.965, 0.95), xytext=(0.965, 0.85), xycoords='axes fraction',
                ha='center', va='center', fontsize=8, fontweight='bold', zorder=6,
                arrowprops=dict(arrowstyle='-|>', color='black', lw=1.2))


def new_figure(width_in, height_in):
    """A Figure with an Agg canvas, without pyplot."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    fig = Figure(figsize=(width_in, height_in))
    FigureCanvasAgg(fig)
    return fig


def figure_png(fig, dpi=180):
    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=dpi, bbox_inches='tight')
    buf.seek(0)
    return buf


def point_sizes(values, smin=18, smax=260):
    """Marker areas proportional to value (square-root scaling)."""
    if not values:
        return []
    vmax = max(values) or 1
    return [smin + (smax - smin) * math.sqrt(max(v, 0) / vmax) for v in values]


def points_inside(boundary, points):
    """Number of (lon, lat) points inside the boundary (None without a boundary)."""
    if boundary is None or boundary.is_empty:
        return None
    from shapely.geometry import Point
    from shapely.prepared import prep
    pb = prep(boundary.buffer(0))
    return sum(1 for lon, lat in points if pb.covers(Point(lon, lat)))


# ─── Systematic order ─────────────────────────────────────────────────────────
#
# Systematic order of species in report tables.
#
# The Chronicle of Nature programme (2002) asks for species lists «з дотриманням
# останніх класифікаційних систем», i.e. class → order → family → species, not
# alphabetical and not by count. Classes and orders follow the sequence used in
# Ukrainian checklists; families inside an order and species inside a family are
# alphabetical, which is an approximation of the phylogenetic sequence.

CLASS_SEQUENCE = ('Mammalia', 'Aves', 'Reptilia', 'Amphibia', 'Actinopterygii', 'Insecta')

ORDER_SEQUENCE = (
    # Mammalia
    'Erinaceomorpha', 'Soricomorpha', 'Eulipotyphla', 'Chiroptera', 'Primates', 'Lagomorpha',
    'Rodentia', 'Carnivora', 'Perissodactyla', 'Artiodactyla',
    # Aves (Voous-style sequence, as in the species tables)
    'Gaviiformes', 'Podicipediformes', 'Procellariiformes', 'Pelecaniformes', 'Suliformes', 'Ciconiiformes',
    'Phoenicopteriformes', 'Anseriformes', 'Accipitriformes', 'Falconiformes', 'Galliformes',
    'Gruiformes', 'Otidiformes', 'Charadriiformes', 'Columbiformes', 'Psittaciformes',
    'Cuculiformes', 'Strigiformes',
    'Caprimulgiformes', 'Apodiformes', 'Coraciiformes', 'Upupiformes', 'Upupiiformes',
    'Bucerotiformes', 'Piciformes', 'Passeriformes',
    # Reptilia, Amphibia
    'Testudines', 'Squamata', 'Caudata', 'Anura',
)


def systematic_key(row):
    """Sort key for a species row with optional 'class', 'order', 'family', 'latin'."""
    def pos(seq, value):
        return (seq.index(value), '') if value in seq else (len(seq), value or '￿')
    return (pos(CLASS_SEQUENCE, row.get('class')), pos(ORDER_SEQUENCE, row.get('order')),
            row.get('family') or '￿', row.get('latin') or '')


# ─── DOCX helpers ─────────────────────────────────────────────────────────────

REF_RE = re.compile(r'\{(tab|fig):([a-z0-9_]+)\}')   # «{tab:species}» in a text: a REF field
BOOKMARK_PREFIX = 'pam_'      # other modules use their own, so merged reports do not collide
NUMBER_RE = re.compile(r'^-?\d+(?:[.,]\d+)?$')   # numeric text: right-aligned


class DocxWriter:
    """python-docx in Chronicle-of-Nature style, with numbering done by Word.

    Typography follows the Chronicle volumes (``REPORT_FORMAT.md``): A4, margins
    3/1/2/2 cm, Times New Roman 14 pt, line spacing 1.5, first-line indent 1.25 cm.

    Nothing is numbered in plain text, so sections, tables and figures can be
    moved or the report pasted into a Chronicle volume and Word renumbers them:

    * headings carry a multilevel list (1., 1.1., 1.1.1.) bound to the Heading
      styles, so the numbers are not part of the heading text;
    * table and figure numbers are ``SEQ`` fields (the same ones Word's
      «Insert Caption» makes); the number is written as the field's current
      result, and F9 refreshes it after a move;
    * ``{tab:key}`` / ``{fig:key}`` in any text becomes a ``REF`` field to the
      number of the table or figure written with that ``key``, before or after.
    """

    FONT = 'Times New Roman'
    BODY_PT = 14
    TABLE_PT = 11
    SEQ_NAMES = {'Рис.': 'Рисунок', 'Fig.': 'Figure'}

    def __init__(self, table_word='Таблиця', figure_word='Рис.'):
        from docx import Document
        from docx.shared import Cm
        self.doc = Document()
        section = self.doc.sections[0]
        section.page_height, section.page_width = Cm(29.7), Cm(21.0)
        section.left_margin, section.right_margin = Cm(3.0), Cm(1.0)
        section.top_margin = section.bottom_margin = Cm(2.0)
        self.table_word = table_word
        self.figure_word = figure_word
        self.table_seq = table_word
        self.figure_seq = self.SEQ_NAMES.get(figure_word, figure_word.rstrip('.'))
        self.n_tables = 0
        self.n_figures = 0
        self.content_width_cm = 17.0
        self.latin_names = set()     # printed in italics wherever they occur
        self.red_names = set()       # Red Data Book species: printed in red
        self._name_re = None
        self._numbers = {}           # (kind, key) -> number
        self._refs = []              # (run with the shown number, kind, key), filled in save()
        self._setup_styles()
        self._setup_heading_numbering()

    # ── styles ──
    @classmethod
    def _set_font(cls, rpr_owner, name=None):
        """Font on every script slot; theme fonts removed so they cannot override it."""
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        rpr = rpr_owner.get_or_add_rPr()
        rfonts = rpr.find(qn('w:rFonts'))
        if rfonts is None:
            rfonts = OxmlElement('w:rFonts')
            rpr.insert(0, rfonts)
        for attr in ('w:asciiTheme', 'w:hAnsiTheme', 'w:cstheme', 'w:eastAsiaTheme'):
            rfonts.attrib.pop(qn(attr), None)
        for attr in ('w:ascii', 'w:hAnsi', 'w:cs', 'w:eastAsia'):
            rfonts.set(qn(attr), name or cls.FONT)

    def _setup_styles(self):
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.shared import Cm, Pt, RGBColor
        styles = self.doc.styles
        normal = styles['Normal']
        normal.font.size = Pt(self.BODY_PT)
        self._set_font(normal.element)
        pf = normal.paragraph_format
        pf.line_spacing = 1.5
        pf.space_before = pf.space_after = Pt(0)
        pf.first_line_indent = Cm(1.25)
        pf.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        for level in (1, 2, 3):
            st = styles[f'Heading {level}']
            self._set_font(st.element)
            st.font.size = Pt(self.BODY_PT)
            st.font.bold = True
            st.font.italic = False
            st.font.color.rgb = RGBColor(0, 0, 0)
            hpf = st.paragraph_format
            hpf.first_line_indent = Cm(0)
            hpf.left_indent = Cm(0)
            hpf.alignment = WD_ALIGN_PARAGRAPH.LEFT
            hpf.space_before = Pt(12)
            hpf.space_after = Pt(6)
            hpf.line_spacing = 1.0
            hpf.keep_with_next = True
        bullet = styles['List Bullet']
        bullet.paragraph_format.first_line_indent = Cm(-0.63)
        bullet.paragraph_format.left_indent = Cm(1.88)

    def _setup_heading_numbering(self):
        """Multilevel list 1. / 1.1. / 1.1.1. bound to Heading 1-3."""
        from docx.oxml import parse_xml
        from docx.oxml.ns import nsdecls, qn
        numbering = self.doc.part.numbering_part.element
        abstract_ids = [int(a.get(qn('w:abstractNumId'))) for a in numbering.findall(qn('w:abstractNum'))]
        num_ids = [int(n.get(qn('w:numId'))) for n in numbering.findall(qn('w:num'))]
        abstract_id = max(abstract_ids, default=0) + 1
        num_id = max(num_ids, default=0) + 1
        levels = ''.join(
            f'<w:lvl w:ilvl="{i}"><w:start w:val="1"/><w:numFmt w:val="decimal"/>'
            f'<w:pStyle w:val="Heading{i + 1}"/><w:suff w:val="space"/>'
            f'<w:lvlText w:val="{"".join(f"%{k + 1}." for k in range(i + 1))}"/>'
            f'<w:lvlJc w:val="left"/><w:pPr><w:ind w:left="0" w:firstLine="0"/></w:pPr></w:lvl>'
            for i in range(3))
        abstract = parse_xml(f'<w:abstractNum {nsdecls("w")} w:abstractNumId="{abstract_id}">'
                             f'<w:multiLevelType w:val="multilevel"/>{levels}</w:abstractNum>')
        first_num = numbering.find(qn('w:num'))
        if first_num is not None:
            first_num.addprevious(abstract)
        else:
            numbering.append(abstract)
        numbering.append(parse_xml(f'<w:num {nsdecls("w")} w:numId="{num_id}">'
                                   f'<w:abstractNumId w:val="{abstract_id}"/></w:num>'))
        for level in (1, 2, 3):
            numpr = self.doc.styles[f'Heading {level}'].element.get_or_add_pPr().get_or_add_numPr()
            numpr.get_or_add_ilvl().val = level - 1
            numpr.get_or_add_numId().val = num_id

    # ── text with Latin names in italics and Red Book names in red ──
    def set_names(self, latin=(), red=()):
        """Names to italicise (Latin) and to print red (Red Data Book species, any language)."""
        self.latin_names = {n for n in latin if n}
        self.red_names = {n for n in red if n}
        names = sorted(self.latin_names | self.red_names, key=len, reverse=True)
        self._name_re = (re.compile(r'(?<!\w)(' + '|'.join(re.escape(n) for n in names) + r')(?!\w)')
                         if names else None)

    def _add_text(self, p, text, bold=False, italic=False, size=None, red_ok=True):
        from docx.shared import Pt, RGBColor
        text = '' if text is None else str(text)
        parts = REF_RE.split(text)
        if len(parts) > 1:
            for i in range(0, len(parts), 3):
                if parts[i]:
                    self._add_text(p, parts[i], bold, italic, size, red_ok)
                if i + 2 < len(parts):
                    kind, key = parts[i + 1], parts[i + 2]
                    shown = self._field(p, f'REF {BOOKMARK_PREFIX}{kind}_{key} \\h', '', bold=bold)
                    if size:
                        shown.font.size = Pt(size)
                    self._refs.append((shown, kind, key))
            return p
        pieces = []
        if self._name_re is None:
            pieces = [(text, False, False)]
        else:
            pos = 0
            for m in self._name_re.finditer(text):
                if m.start() > pos:
                    pieces.append((text[pos:m.start()], False, False))
                name = m.group(0)
                pieces.append((name, name in self.latin_names, red_ok and name in self.red_names))
                pos = m.end()
            if pos < len(text):
                pieces.append((text[pos:], False, False))
        for piece, is_latin, is_red in pieces:
            run = p.add_run(piece)
            run.bold = bold or None
            run.italic = (italic or is_latin) or None
            if size:
                run.font.size = Pt(size)
            if is_red:
                run.font.color.rgb = RGBColor(0xC0, 0, 0)
        return p

    def _plain(self, p, align=None, line_spacing=None, indent=False):
        from docx.shared import Cm
        pf = p.paragraph_format
        if not indent:
            pf.first_line_indent = Cm(0)
        if align is not None:
            pf.alignment = align
        if line_spacing is not None:
            pf.line_spacing = line_spacing
        return p

    @staticmethod
    def _mark_size(p, pt):
        """Font size of the paragraph mark, which sets the height of an empty line."""
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        ppr = p._p.get_or_add_pPr()
        rpr = ppr.find(qn('w:rPr'))
        if rpr is None:
            rpr = OxmlElement('w:rPr')
            ppr.append(rpr)
        for tag in ('w:sz', 'w:szCs'):
            el = rpr.find(qn(tag))
            if el is None:
                el = OxmlElement(tag)
                rpr.append(el)
            el.set(qn('w:val'), str(int(pt * 2)))

    def _field(self, p, instr, result, bold=False, bookmark=None):
        """A Word field (SEQ, REF …) with its current result already shown.

        ``bookmark``: (kind, key) makes the field a target of REF fields.
        Returns the run with the result.
        """
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn

        def char(kind):
            r = p.add_run()
            el = OxmlElement('w:fldChar')
            el.set(qn('w:fldCharType'), kind)
            r._r.append(el)

        def mark(tag):
            el = OxmlElement(tag)
            el.set(qn('w:id'), str(1000 + len(self._numbers)))
            if tag == 'w:bookmarkStart':
                el.set(qn('w:name'), f'{BOOKMARK_PREFIX}{bookmark[0]}_{bookmark[1]}')
            p._p.append(el)
        if bookmark:
            self._numbers[bookmark] = result
            mark('w:bookmarkStart')
        char('begin')
        r = p.add_run()
        it = OxmlElement('w:instrText')
        it.set(qn('xml:space'), 'preserve')
        it.text = f' {instr} '
        r._r.append(it)
        char('separate')
        shown = p.add_run(str(result))
        shown.bold = bold or None
        char('end')
        if bookmark:
            mark('w:bookmarkEnd')
        return shown

    # ── blocks ──
    def title(self, text, subtitle_lines=(), own_page=False):
        """Title block; ``own_page`` ends it with a page break, so that it can be
        deleted in one go when the report is pasted into another document."""
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.shared import Pt
        p = self._plain(self.doc.add_paragraph(), WD_ALIGN_PARAGRAPH.CENTER, 1.0)
        p.paragraph_format.space_after = Pt(6)
        self._add_text(p, text, bold=True, size=16)
        for line in subtitle_lines:
            self._add_text(self._plain(self.doc.add_paragraph(), WD_ALIGN_PARAGRAPH.CENTER), line)
        if own_page:
            self.page_break()
        else:
            self.doc.add_paragraph()

    def heading(self, text, level=1):
        self.doc.add_heading(text, level=level)

    def para(self, text, italic=False, size=None, bold=False):
        p = self.doc.add_paragraph()
        self._add_text(p, text, bold=bold, italic=italic, size=size)
        return p

    def bullets(self, items):
        for item in items:
            self._add_text(self.doc.add_paragraph(style='List Bullet'), item)

    def next_table_number(self):
        return self.n_tables + 1

    def next_figure_number(self):
        return self.n_figures + 1

    def table(self, caption, header, rows, col_widths_cm=None, font_size=None, note=None,
              group_rows=(), red_rows=(), name_cols=(), key=None, center_cols=()):
        """Numbered table: «Таблиця N» right-aligned, the title centred below it.

        ``header`` may be None (a two-column fact sheet, say). ``group_rows``
        are row indices printed bold (class headings); ``red_rows`` are Red
        Data Book species, whose cells in ``name_cols`` are printed red.
        ``key`` lets a text refer to the table as ``{tab:key}``; ``center_cols``
        are centred whatever they hold (numbers mixed with text and dashes).
        """
        from docx.enum.table import WD_TABLE_ALIGNMENT
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml import OxmlElement
        from docx.shared import Cm, Pt
        size = font_size or self.TABLE_PT
        self.n_tables += 1
        num = self._plain(self.doc.add_paragraph(), WD_ALIGN_PARAGRAPH.RIGHT)
        num.paragraph_format.space_before = Pt(10)
        num.paragraph_format.keep_with_next = True
        num.add_run(f'{self.table_word} ')
        self._field(num, f'SEQ {self.table_seq} \\* ARABIC', self.n_tables,
                    bookmark=('tab', key) if key else None)
        cap = self._plain(self.doc.add_paragraph(), WD_ALIGN_PARAGRAPH.CENTER, 1.0)
        cap.paragraph_format.space_after = Pt(4)
        cap.paragraph_format.keep_with_next = True
        self._add_text(cap, caption)

        ncols = len(header) if header else len(rows[0]) if rows else 1
        table = self.doc.add_table(rows=1 if header else 0, cols=ncols)
        table.style = 'Table Grid'
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        table.autofit = False
        wide = ncols >= 9
        if wide:
            self._tight_cells(table)

        head_size = min(size, 8 if wide else 9) if ncols >= 6 else size

        def fill(cell, value, bold=False, align=WD_ALIGN_PARAGRAPH.LEFT, red_ok=False, pt=size):
            p = cell.paragraphs[0]
            for r in list(p.runs):
                r._r.getparent().remove(r._r)
            p = self._plain(p, align, 1.0)
            self._mark_size(p, pt)       # empty cells must not keep the 14 pt line height
            self._add_text(p, '' if value is None else value, bold=bold, size=pt, red_ok=red_ok)

        for i, h in enumerate(header or ()):
            fill(table.rows[0].cells[i], h, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, pt=head_size)
        if header:
            table.rows[0].repeat_table_header = True
        group_rows, red_rows, name_cols = set(group_rows), set(red_rows), set(name_cols)
        for ri, row in enumerate(rows):
            added = table.add_row()
            added._tr.get_or_add_trPr().append(OxmlElement('w:cantSplit'))   # no row over two pages
            cells = added.cells
            for i, value in enumerate(row):
                numeric = (isinstance(value, (int, float)) and not isinstance(value, bool)) or                     bool(isinstance(value, str) and NUMBER_RE.match(value))
                fill(cells[i], value, bold=ri in group_rows,
                     align=(WD_ALIGN_PARAGRAPH.CENTER if i in center_cols else
                            WD_ALIGN_PARAGRAPH.RIGHT if numeric and i else WD_ALIGN_PARAGRAPH.LEFT),
                     red_ok=ri in red_rows and i in name_cols)
        if col_widths_cm:
            for i, w in enumerate(col_widths_cm):
                if i < len(table.columns) and w:
                    table.columns[i].width = Cm(w)
            for row in table.rows:
                for i, w in enumerate(col_widths_cm):
                    if i < len(row.cells) and w:
                        row.cells[i].width = Cm(w)
        # Class headings run over the whole width of the table.
        first = 1 if header else 0
        for ri in group_rows:
            if ncols > 1 and not any(rows[ri][1:]):
                cells = table.rows[first + ri].cells
                for cell in cells[1:]:
                    for extra in cell.paragraphs[1:]:
                        extra._p.getparent().remove(extra._p)
                merged = cells[0].merge(cells[-1])
                for extra in merged.paragraphs[1:]:
                    extra._p.getparent().remove(extra._p)
        if note:
            p = self._plain(self.doc.add_paragraph(), WD_ALIGN_PARAGRAPH.JUSTIFY, 1.0)
            p.paragraph_format.space_before = Pt(4)
            self._add_text(p, note, size=size)
        self.doc.add_paragraph()
        return self.n_tables

    @staticmethod
    def _tight_cells(table, twips=45):
        """Side margins of 0.8 mm instead of Word's 1.9: many columns on one page width."""
        from docx.oxml import parse_xml
        from docx.oxml.ns import nsdecls
        table._tbl.tblPr.append(parse_xml(
            f'<w:tblCellMar {nsdecls("w")}><w:left w:w="{twips}" w:type="dxa"/>'
            f'<w:right w:w="{twips}" w:type="dxa"/></w:tblCellMar>'))

    def figure(self, png, caption, width_cm=None, key=None):
        """Picture with «Рис. N. caption» centred below it."""
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.shared import Cm, Pt
        self.n_figures += 1
        self.doc.add_picture(png, width=Cm(width_cm or self.content_width_cm))
        pic = self._plain(self.doc.paragraphs[-1], WD_ALIGN_PARAGRAPH.CENTER, 1.0)
        pic.paragraph_format.space_before = Pt(8)
        pic.paragraph_format.keep_with_next = True
        cap = self._plain(self.doc.add_paragraph(), WD_ALIGN_PARAGRAPH.CENTER, 1.0)
        cap.paragraph_format.space_before = Pt(4)
        cap.paragraph_format.space_after = Pt(10)
        cap.add_run(f'{self.figure_word} ')
        self._field(cap, f'SEQ {self.figure_seq} \\* ARABIC', self.n_figures,
                    bookmark=('fig', key) if key else None)
        cap.add_run('. ')
        self._add_text(cap, caption, red_ok=False)
        return self.n_figures

    def page_break(self):
        self.doc.add_page_break()

    def save(self, path):
        for run, kind, key in self._refs:
            run.text = str(self._numbers[(kind, key)])
        self.doc.save(path)


# ─── Background jobs (file based: works across gunicorn workers) ──────────────

JOB_TTL_SECONDS = 6 * 3600
JOB_ID_RE = re.compile(r'^[0-9a-f]{32}$')


class JobStore:
    """Status JSON and output file per job in one directory.

    Polling may land on another gunicorn worker than the one running the job,
    so the state lives on disk, not in memory.
    """

    def __init__(self, root):
        self.root = root

    def _dir(self):
        os.makedirs(self.root, exist_ok=True)
        return self.root

    def status_path(self, job_id):
        return os.path.join(self._dir(), f'{job_id}.json')

    def output_path(self, job_id, kind=''):
        """The report, or a second file of the job (``kind='todo'``)."""
        return os.path.join(self._dir(), f"{job_id}{'.' + kind if kind else ''}.docx")

    def create(self, user_id, meta=None):
        self.cleanup()
        job_id = uuid.uuid4().hex
        self.write(job_id, {'status': 'queued', 'progress': 0, 'message': '', 'user_id': user_id,
                            'created': time.time(), 'meta': meta or {}})
        return job_id

    def write(self, job_id, state):
        path = self.status_path(job_id)
        tmp = f'{path}.{os.getpid()}.{threading.get_ident()}.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(state, fh, ensure_ascii=False, default=str)
        os.replace(tmp, path)

    def read(self, job_id):
        if not JOB_ID_RE.match(job_id or ''):
            return None
        try:
            with open(self.status_path(job_id), encoding='utf-8') as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def update(self, job_id, **changes):
        state = self.read(job_id) or {}
        state.update(changes)
        self.write(job_id, state)

    def cleanup(self):
        now = time.time()
        try:
            names = os.listdir(self._dir())
        except OSError:
            return
        for name in names:
            path = os.path.join(self.root, name)
            try:
                if now - os.path.getmtime(path) > JOB_TTL_SECONDS:
                    os.remove(path)
            except OSError:
                pass


def run_job(app, store, job_id, build):
    """Run ``build(progress)`` in a thread; ``build`` returns the DOCX path it wrote."""
    def progress(pct, message=''):
        store.update(job_id, status='running', progress=int(pct), message=message)

    def target():
        with app.app_context():
            try:
                progress(1)
                build(progress)
                store.update(job_id, status='done', progress=100, message='')
            except Exception as exc:
                app.logger.error(f"Report job {job_id} failed: {exc}", exc_info=True)
                store.update(job_id, status='failed', message=str(exc)[:300])

    thread = threading.Thread(target=target, name=f'report-{job_id[:8]}', daemon=True)
    thread.start()
    return thread


def safe_filename(text):
    """ASCII-safe file name stem."""
    text = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode()
    text = re.sub(r'[^A-Za-z0-9._-]+', '_', text).strip('_')
    return text[:80] or 'report'
