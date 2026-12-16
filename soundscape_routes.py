# SPDX-License-Identifier: AGPL-3.0-only
"""Routes of the PAM soundscape page (Beta): the sound environment by frequency and time.

No species detections are involved: the page shows per-band spectral indices (power, noise,
activity, complexity, ...) computed outside biomon and stored by migration 0013. Filters
(institutions / ecoregions, dates), a map to switch locations on and off, and two-handle
sliders for frequency and hour of day; every chart is built on the fly for that subset.
Data access follows the module's institution rules; coordinates go through CoordView.
"""
import threading
import time
from datetime import date, datetime, timedelta

from flask import current_app, flash, g, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import text

from app.utils.decorators import role_required

from . import pam_bp
from . import access as pam_access
from . import soundscape as ss
from .coord_privacy import CoordView
from .ecoregions import ScopeSelection, ecoregions_of_locations
from .domain import _
from .utils import get_institution_filter, get_pam_db_connection

# Open to everyone, anonymous visitors included (since 2026-12-15): data are limited by the
# module's institution rules (anonymous = public locations) and coordinates by CoordView.
# Set a role (e.g. 'admin') to restrict page and API again, and guard the card in pam_home.html.
SOUNDSCAPE_MIN_ROLE = None

CACHE_TTL_SECONDS = 600
CACHE_MAX_ENTRIES = 24
# Default upper frequency (Hz): almost all recordings are 24 kHz; higher bands stay reachable on the slider.
DEFAULT_F_HI = 12000
PICKER_ORDER = ('psd', ss.PMN, 'bgn', 'p95', 'act', 'aci', 'ent')

_cache = {}
_cache_lock = threading.Lock()


def _cache_get(key, build):
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_SECONDS:
            return hit[1]
    value = build()
    with _cache_lock:
        if len(_cache) >= CACHE_MAX_ENTRIES:
            _cache.pop(min(_cache, key=lambda k: _cache[k][0]), None)
        _cache[key] = (now, value)
    return value


def _is_admin():
    return current_user.is_authenticated and current_user.has_role('admin')


def _access_key():
    if _is_admin():
        return ('admin',)
    return tuple(sorted(pam_access.allowed_institution_ids(current_user) or ()))


def _parse_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date() if value else None
    except ValueError:
        return None


def _float(name, default, lo, hi):
    try:
        v = float(request.args.get(name, default))
    except (TypeError, ValueError):
        v = default
    return min(max(v, lo), hi)


def _scope():
    """Institution selection from the shared scope picker (institutions + ecoregions)."""
    from .routes import _dashboard_institution_filter
    sel = _dashboard_institution_filter()
    if isinstance(sel, ScopeSelection):
        # A region pick selects the locations standing in it (since 2026-12-16).
        return ScopeSelection(tuple(sorted(sel.institution_ids)), tuple(sorted(sel.ecoregions)))
    if isinstance(sel, str):
        sel = [int(x) for x in sel.split(',') if x.strip().isdigit()]
    return tuple(sorted(sel or ()))


def _scope_locations(conn, reg, scope, start, end):
    """Locations of the scope that have soundscape data in [start, end] (or any, if no dates)."""
    cond, params = get_institution_filter(
        pam_access.allowed_institution_ids(current_user), _is_admin(),
        selected_inst_id=scope if isinstance(scope, ScopeSelection) else (list(scope) or None))
    params = dict(params, fs=reg.feature_set_id)
    date_sql = ''
    if start and end:
        date_sql = 'AND d.day BETWEEN :start AND :end'
        params.update(start=start, end=end)
    rows = conn.execute(text(f"""
        SELECT l.location_id, l.location_name, l.location_name_en, l.lat, l.lon, l.lat_public, l.lon_public,
               min(d.day) AS first_day, max(d.day) AS last_day, sum(d.n_rec) AS n_rec,
               max((SELECT max(b) FROM unnest(d.n_bands) b)) AS max_bands
        FROM soundscape_days d JOIN locations l ON l.location_id = d.location_id
        WHERE d.feature_set_id = :fs AND {cond} {date_sql}
        GROUP BY l.location_id
        ORDER BY l.location_name
    """), params).fetchall()
    return rows


def _biotopes(conn, loc_ids):
    if not loc_ids:
        return {}
    rows = conn.execute(text("""
        SELECT lb.location_id, b.name_ua, b.name_en FROM location_biotopes lb
        JOIN biotopes b ON b.id = lb.biotope_id WHERE lb.location_id = ANY(:ids)
        ORDER BY b.name_ua
    """), {'ids': list(loc_ids)}).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r.location_id, []).append(r.name_en if g.lang_code == 'en' and r.name_en else r.name_ua)
    return out


def _params(conn, reg):
    """Validated request parameters, with the subset limited to locations the user may see."""
    args = request.args
    start, end = _parse_date(args.get('start_date')), _parse_date(args.get('end_date'))
    scope = _scope()
    locs = _cache_get(('locs', _access_key(), scope, None, None),
                      lambda: _scope_locations(conn, reg, scope, None, None))
    allowed = {r.location_id for r in locs}
    if not (start and end) or start > end:
        last = max((r.last_day for r in locs), default=date.today())
        start, end = last - timedelta(days=364), last
    picked = [int(x) for x in args.get('loc', '').split(',') if x.strip().isdigit()]
    picked = [x for x in picked if x in allowed] if args.get('loc') else sorted(allowed)
    code = args.get('index', 'psd')
    if code != ss.PMN and (reg.get(code) is None or reg.get(code).kind != 'spectral'):
        code = 'psd'
    max_bands = max((r.max_bands or 0 for r in locs if r.location_id in picked), default=0)
    f_top = max_bands * reg.band_hz
    return {
        'start': start, 'end': end, 'scope': scope, 'locs': picked, 'code': code,
        'f_lo': _float('f_lo', 0, 0, max(f_top, 1)), 'f_hi': _float('f_hi', min(DEFAULT_F_HI, f_top) or f_top, 0, max(f_top, 1)),
        'h_lo': int(_float('h_lo', 0, 0, 23)), 'h_hi': int(_float('h_hi', 24, 1, 24)),
        'width': max_bands, 'f_top': f_top,
    }


@pam_bp.route('/<lang_code>/pam/soundscape')
def pam_soundscape_page(lang_code):
    g.lang_code = lang_code
    if SOUNDSCAPE_MIN_ROLE:
        return login_required(role_required(SOUNDSCAPE_MIN_ROLE)(_render_page))(lang_code)
    return _render_page(lang_code)


def _render_page(lang_code):
    conn = None
    try:
        conn = get_pam_db_connection()
        ready = ss.tables_ready(conn)
        reg = ss.load_registry(conn) if ready else None
        indices = []
        if reg:
            for code in PICKER_ORDER:
                if code == ss.PMN:
                    if reg.get('psd') and reg.get('bgn'):
                        indices.append({'code': code, 'title': _('Потужність над фоном (PMN)'), 'unit': 'dB'})
                elif reg.get(code):
                    d = reg.get(code)
                    indices.append({'code': code, 'title': d.title(lang_code), 'unit': d.unit})
        return render_template('pam_soundscape.html', ready=bool(reg), indices=indices,
                               band_hz=reg.band_hz if reg else 93.75,
                               default_f_hi=DEFAULT_F_HI)
    except Exception as e:
        current_app.logger.error(f"Error loading PAM soundscape page: {e}", exc_info=True)
        flash(_("Помилка завантаження сторінки."), 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))
    finally:
        if conn is not None:
            conn.close()


def _api(lang_code, name, produce):
    g.lang_code = lang_code
    if SOUNDSCAPE_MIN_ROLE and not (current_user.is_authenticated
                                    and current_user.has_role(SOUNDSCAPE_MIN_ROLE)):
        return jsonify({'error': 'Forbidden'}), 403
    conn = None
    try:
        conn = get_pam_db_connection()
        if not ss.tables_ready(conn):
            return jsonify({'error': 'not_ready'}), 503
        reg = _cache_get(('reg',), lambda: ss.load_registry(conn))
        if reg is None:
            return jsonify({'error': 'no_data'}), 404
        return produce(conn, reg, _params(conn, reg))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"Error in PAM soundscape {name} API: {e}", exc_info=True)
        return jsonify({'error': 'Server error'}), 500
    finally:
        if conn is not None:
            conn.close()


@pam_bp.route('/<lang_code>/api/pam/soundscape/scope')
def api_pam_soundscape_scope(lang_code):
    """Institutions / ecoregions for the picker, locations with data, coverage, frequency limit."""
    def produce(conn, reg, p):
        cond, params = get_institution_filter(pam_access.allowed_institution_ids(current_user), _is_admin())
        insts = conn.execute(text(f"""
            SELECT DISTINCT i.id, i.name_uk, i.name_en FROM institutions i
            JOIN location_institutions li ON li.institution_id = i.id
            JOIN locations l ON l.location_id = li.location_id
            WHERE {cond} AND EXISTS (SELECT 1 FROM soundscape_days d WHERE d.location_id = l.location_id)
            ORDER BY i.name_uk
        """), params).fetchall()
        institutions = [{'id': str(r.id), 'text': r.name_en if lang_code == 'en' and r.name_en else r.name_uk}
                        for r in insts]
        locs = _scope_locations(conn, reg, p['scope'], None, None)
        coords = CoordView(conn, current_user)
        bios = _biotopes(conn, [r.location_id for r in locs])
        out = []
        for r in locs:
            lat, lon = coords.point(r.location_id, r.lat, r.lon, r.lat_public, r.lon_public)
            out.append({'id': r.location_id,
                        'name': r.location_name_en if lang_code == 'en' and r.location_name_en else r.location_name,
                        'lat': lat, 'lon': lon, 'first': r.first_day.isoformat(), 'last': r.last_day.isoformat(),
                        'n_rec': int(r.n_rec), 'f_max': round((r.max_bands or 0) * reg.band_hz),
                        'biotopes': bios.get(r.location_id, [])})
        return jsonify({
            'institutions': institutions,
            'ecoregions': ecoregions_of_locations(conn, lang_code, f"""{cond} AND EXISTS (
                SELECT 1 FROM soundscape_days d WHERE d.location_id = l.location_id)""", params),
            'locations': out, 'band_hz': reg.band_hz,
            'default_start': p['start'].isoformat(), 'default_end': p['end'].isoformat(),
        })
    return _api(lang_code, 'scope', produce)


def _accs(conn, reg, p):
    key = ('acc', _access_key(), tuple(p['locs']), p['start'], p['end'])
    codes = ('psd', 'bgn', 'p95', 'act', 'aci', 'ent')
    return _cache_get(key, lambda: ss.accumulate(conn, reg, p['locs'], p['start'], p['end'], codes))


@pam_bp.route('/<lang_code>/api/pam/soundscape/summary')
def api_pam_soundscape_summary(lang_code):
    """Diel spectrum, hourly indices and one value per location for the subset and ranges."""
    def produce(conn, reg, p):
        if not p['locs'] or not p['width']:
            return jsonify({'empty': True})
        accs = _accs(conn, reg, p)
        width = p['width']
        m, n = ss.diel_matrix(accs, reg, p['locs'], p['code'], width)
        bands = ss.band_slice(reg.band_hz, width, p['f_lo'], p['f_hi'])
        sub = m[:, bands] if bands.size else m[:, :0]
        lines = ss.hourly_lines(accs, reg, p['locs'], width, p['f_lo'], p['f_hi'])
        values = ss.location_values(accs, reg, p['locs'], p['code'], width, p['f_lo'], p['f_hi'],
                                    p['h_lo'], p['h_hi'])
        return jsonify({
            'start': p['start'].isoformat(), 'end': p['end'].isoformat(), 'index': p['code'],
            'band_hz': reg.band_hz, 'f_top': p['f_top'],
            'band_from': int(bands[0]) if bands.size else 0, 'band_to': int(bands[-1]) if bands.size else 0,
            'diel': [[ss._r(x) for x in row] for row in sub.tolist()],
            'hour_n': lines['n'], 'lines': lines,
            'locations': {str(k): v for k, v in values.items()},
        })
    return _api(lang_code, 'summary', produce)


@pam_bp.route('/<lang_code>/api/pam/soundscape/series')
def api_pam_soundscape_series(lang_code):
    """Day-by-day value of the index for the subset, within the frequency and hour ranges."""
    def produce(conn, reg, p):
        if not p['locs']:
            return jsonify({'points': []})
        key = ('series', _access_key(), tuple(p['locs']), p['start'], p['end'], p['code'],
               p['f_lo'], p['f_hi'], p['h_lo'], p['h_hi'])
        try:
            pts = _cache_get(key, lambda: ss.series(conn, reg, p['locs'], p['start'], p['end'], p['code'],
                                                     p['f_lo'], p['f_hi'], p['h_lo'], p['h_hi']))
        except ValueError:
            return jsonify({'error': 'too_many_rows'}), 400
        return jsonify({'points': pts})
    return _api(lang_code, 'series', produce)


@pam_bp.route('/<lang_code>/api/pam/soundscape/strip')
def api_pam_soundscape_strip(lang_code):
    """False-colour day strips for one location (at most STRIP_MAX_DAYS days)."""
    def produce(conn, reg, p):
        loc = request.args.get('strip_loc', type=int)
        if loc not in p['locs']:
            return jsonify({'error': 'Location not in the subset'}), 404
        # Without a start date: the last STRIP_MAX_DAYS of the period.
        s = _parse_date(request.args.get('strip_start')) or max(
            p['start'], p['end'] - timedelta(days=ss.STRIP_MAX_DAYS - 1))
        return jsonify(ss.strip(conn, reg, loc, s, p['end']))
    return _api(lang_code, 'strip', produce)
