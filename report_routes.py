# SPDX-License-Identifier: AGPL-3.0-only
"""Routes of the downloadable PAM report (Beta).

The acoustic twin of shared-ct ``report_routes.py`` (independent copy).

The page picks an institution, a period (a year or any dates) and a territory
boundary (from the geodata database, a KML/KMZ upload or none), then builds a
DOCX in a background thread and offers it for download, with a second file
«Що доробити» (``report_todo.py``) that is not part of the report.

Access: ``REPORT_MIN_ROLE`` (analyst, so managers and admins too; admin only
until 2026-12-31). Below admin, the institutions on offer are those the user
has PAM access to (``access.allowed_institution_ids``), checked again on the
server when the job starts. Recorder coordinates are exact only for an admin
and a manager of that institution, shifted for the rest (``coord_privacy``).
"""
import os
from datetime import date, datetime

from flask import (abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   send_file, url_for)
from flask_login import current_user, login_required
from sqlalchemy import text

from app.utils.decorators import role_required

from . import pam_bp
from . import access as pam_access
from . import coord_privacy
from . import gap_analysis as ga
from . import report_compare as rc
from . import report_kit as rk
from . import report_pam
from . import report_todo
from .domain import _
from .utils import _confidence_filter_sql, _confidence_value_sql, get_pam_engine

REPORT_MIN_ROLE = 'analyst'
MIN_REPORT_YEAR = 2010


def _is_admin():
    return current_user.is_authenticated and current_user.has_role('admin')


def can_open_report(user):
    """Whether to show the hub card; the routes check for themselves."""
    if not getattr(user, 'is_authenticated', False) or not user.has_role(REPORT_MIN_ROLE):
        return False
    return pam_access.is_admin(user) or pam_access.has_module_access(user)


def _guard(view):
    """login_required, then the role; PAM routes set g.lang_code themselves."""
    guarded = login_required(role_required(REPORT_MIN_ROLE)(view))

    def wrapper(lang_code, *args):
        g.lang_code = lang_code
        return guarded(lang_code, *args)
    return wrapper


class _Inst:
    def __init__(self, row):
        self.id, self.name_uk, self.name_en, self.code = row.id, row.name_uk, row.name_en, row.code


def _report_institutions():
    """pam_db institutions with locations the user may build a report for."""
    ids = None if _is_admin() else set(pam_access.allowed_institution_ids(current_user) or ())
    if ids is not None and not ids:
        return []
    with get_pam_engine().connect() as conn:
        rows = conn.execute(text("""
            SELECT DISTINCT i.id, i.name_uk, i.name_en, i.code
            FROM institutions i
            JOIN location_institutions li ON li.institution_id = i.id
            ORDER BY i.name_uk
        """)).fetchall()
    return [_Inst(r) for r in rows if ids is None or r.id in ids]


def _species_condition():
    """Species visibility by role (alias ``s``), as on the other PAM pages."""
    if _is_admin():
        return 'TRUE', {}
    roles = sorted(pam_access.role_names(current_user))
    if roles:
        return ('(s.required_role IS NULL OR s.required_role = ANY(:user_roles))',
                {'user_roles': roles})
    return 's.required_role IS NULL', {}


def _institution_or_none(inst_id):
    for inst in _report_institutions():
        if inst.id == inst_id:
            return inst
    return None


def _inst_name(inst, lang):
    return (inst.name_en if lang == 'en' and inst.name_en else inst.name_uk) or inst.code


def _store():
    return rk.JobStore(os.path.join(current_app.instance_path, 'pam_reports'))


def _parse_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date() if value else None
    except ValueError:
        return None


@pam_bp.route('/<lang_code>/pam/report')
def pam_report_page(lang_code):
    g.lang_code = lang_code
    return _guard(_render_report_page)(lang_code)


def _render_report_page(lang_code):
    institutions = _report_institutions()
    if not institutions:
        flash(_('Немає установ, для яких можна сформувати звіт.'), 'warning')
        return redirect(url_for('pam.pam_home', lang_code=g.lang_code))
    return render_template(
        'pam_report.html',
        institutions=[{'id': i.id, 'name': _inst_name(i, g.lang_code)} for i in institutions],
        geodata=rk.geodata_available(current_app),
        docx_ok=rk.docx_available(),
        current_year=date.today().year,
        max_kml_mb=rk.MAX_KML_BYTES // (1024 * 1024),
        threshold_min=ga.MIN_THRESHOLD, threshold_max=ga.MAX_THRESHOLD,
        threshold_default=ga.DEFAULT_THRESHOLD,
        verified_few_days=report_pam.VERIFIED_FEW_DAYS,
        min_det_low=report_pam.MIN_DETECTIONS_LOW, min_det_high=report_pam.MIN_DETECTIONS_HIGH,
        min_det_default=report_pam.MIN_DETECTIONS_DEFAULT,
    )


@pam_bp.route('/<lang_code>/pam/api/report/options')
def api_pam_report_options(lang_code):
    return _guard(_report_options)(lang_code)


def _report_options(lang_code):
    """Years with data and boundary choices for one institution."""
    inst = _institution_or_none(request.args.get('institution_id', type=int))
    if inst is None:
        return jsonify({'error': 'forbidden'}), 403
    with get_pam_engine().connect() as conn:
        years = [int(r[0]) for r in conn.execute(text("""
            SELECT DISTINCT EXTRACT(YEAR FROM r.datetime_start AT TIME ZONE 'Europe/Kyiv')::int AS y
            FROM recordings r
            JOIN location_institutions li ON li.location_id = r.location_id
            WHERE li.institution_id = :inst AND r.datetime_start IS NOT NULL
            ORDER BY y DESC
        """), {'inst': inst.id}).fetchall() if r[0] and r[0] >= MIN_REPORT_YEAR]
    groups, suggested = [], None
    if rk.geodata_available(current_app):
        try:
            groups = rk.list_boundaries(current_app, g.lang_code)
            suggested = rk.suggest_boundary(groups, [inst.name_en, inst.name_uk, inst.code])
        except Exception as exc:
            current_app.logger.warning(f"Report boundaries unavailable: {exc}")
            groups = []
    return jsonify({'years': years, 'groups': groups, 'suggested': suggested,
                    'geodata': bool(groups)})


@pam_bp.route('/<lang_code>/pam/api/report/compare-years')
def api_pam_report_compare_years(lang_code):
    return _guard(_compare_years)(lang_code)


def _compare_years(lang_code):
    """Earlier years the chosen period can be compared with, newest first."""
    inst = _institution_or_none(request.args.get('institution_id', type=int))
    if inst is None:
        return jsonify({'error': _('Немає доступу до цієї установи.')}), 403
    start, end = _period_from_form(request.args)
    if start is None:
        return jsonify({'error': _('Неправильний період.')}), 400
    cond, params = report_pam._inst_condition(inst.id)
    with get_pam_engine().connect() as conn:
        windows, reason = rc.windows_for(conn, cond, params, start, end, date.today())
    return jsonify({'reason': reason, 'years': [
        {'year': w['start'].year, 'label': w['label'], 'recorder_days': w['recorder_days']}
        for w in windows[-2::-1] if w['recorder_days']]})


@pam_bp.route('/<lang_code>/pam/api/report/boundaries/search')
def api_pam_report_boundary_search(lang_code):
    return _guard(_boundary_search)(lang_code)


def _boundary_search(lang_code):
    try:
        return jsonify({'items': rk.search_dzk(current_app, request.args.get('q', ''))})
    except Exception as exc:
        current_app.logger.warning(f"DZK search failed: {exc}")
        return jsonify({'items': []})


@pam_bp.route('/<lang_code>/pam/api/report/boundaries/preview')
def api_pam_report_boundary_preview(lang_code):
    return _guard(_boundary_preview)(lang_code)


def _boundary_preview(lang_code):
    """Simplified GeoJSON of a boundary ref, for the preview map."""
    try:
        geom, name = rk.load_boundary(current_app, request.args.get('ref', ''),
                                      simplify=rk.PREVIEW_TOLERANCE_DEG)
    except Exception as exc:
        current_app.logger.warning(f"Boundary preview failed: {exc}")
        geom, name = None, None
    if geom is None:
        return jsonify({'error': 'not found'}), 404
    return jsonify({'name': name, 'geometry': rk.geometry_to_geojson(geom)})


@pam_bp.route('/<lang_code>/pam/api/report/kml-preview', methods=['POST'])
def api_pam_report_kml_preview(lang_code):
    return _guard(_kml_preview)(lang_code)


def _kml_preview(lang_code):
    upload = request.files.get('kml')
    try:
        geom = rk.parse_kml(upload.read() if upload else b'')
    except rk.BoundaryFileError as exc:
        return jsonify({'error': _('Файл не містить придатного полігона (%(e)s).', e=str(exc))}), 400
    return jsonify({'geometry': rk.geometry_to_geojson(geom.simplify(rk.PREVIEW_TOLERANCE_DEG))})


@pam_bp.route('/<lang_code>/pam/api/report/locations')
def api_pam_report_locations(lang_code):
    return _guard(_report_locations)(lang_code)


@pam_bp.route('/<lang_code>/pam/api/report/verified-count')
def api_pam_report_verified_count(lang_code):
    return _guard(_verified_count)(lang_code)


def _verified_count(lang_code):
    """How much the verified-only report would hold, before building it."""
    inst = _institution_or_none(request.args.get('institution_id', type=int))
    if inst is None:
        return jsonify({'error': _('Немає доступу до цієї установи.')}), 403
    start, end = _period_from_form(request.args)
    if start is None:
        return jsonify({'error': _('Неправильний період.')}), 400
    species_condition, species_params = _species_condition()
    with get_pam_engine().connect() as conn:
        days, species, days_any = report_pam.count_verified(
            conn, inst.id, start, end, species_condition, species_params,
            min_detections=report_pam.clamp_min_detections(request.args.get('min_detections')))
    return jsonify({'days': days, 'species': species, 'days_any': days_any,
                    'few': days < report_pam.VERIFIED_FEW_DAYS})


def _report_locations(lang_code):
    """Valid locations of the institution, for the preview map."""
    inst = _institution_or_none(request.args.get('institution_id', type=int))
    if inst is None:
        return jsonify({'error': 'forbidden'}), 403
    with get_pam_engine().connect() as conn:
        rows = conn.execute(text("""
            SELECT l.location_id AS id, l.location_name AS name, l.lat, l.lon, l.lat_public, l.lon_public
            FROM locations l
            JOIN location_institutions li ON li.location_id = l.location_id
            WHERE li.institution_id = :inst
        """), {'inst': inst.id}).fetchall()
    exact = pam_access.can_manage_institutions(current_user, [inst.id])
    out = []
    for r in rows:
        if r.lat is None or r.lon is None:
            continue
        lat, lon = coord_privacy.shown(exact, r.lat, r.lon, r.lat_public, r.lon_public)
        out.append({'name': r.name, 'lat': float(lat), 'lon': float(lon)})
    return jsonify({'locations': out})


def _period_from_form(form):
    if form.get('period') == 'dates':
        start, end = _parse_date(form.get('start_date')), _parse_date(form.get('end_date'))
    else:
        try:
            year = int(form.get('year', ''))
        except ValueError:
            return None, None
        if year < MIN_REPORT_YEAR or year > date.today().year:
            return None, None
        start, end = date(year, 1, 1), date(year, 12, 31)
    if not start or not end or start > end or start.year < MIN_REPORT_YEAR:
        return None, None
    return start, end


@pam_bp.route('/<lang_code>/pam/api/report/start', methods=['POST'])
def api_pam_report_start(lang_code):
    return _guard(_report_start)(lang_code)


def _report_start(lang_code):
    if not rk.docx_available():
        return jsonify({'error': _('На цьому сервері не встановлено пакет python-docx, тому звіт сформувати не можна.')}), 503
    form = request.form
    inst = _institution_or_none(form.get('institution_id', type=int))
    if inst is None:
        return jsonify({'error': _('Немає доступу до цієї установи.')}), 403
    start, end = _period_from_form(form)
    if start is None:
        return jsonify({'error': _('Неправильний період.')}), 400

    boundary_mode = form.get('boundary_mode', 'none')
    boundary_geojson, boundary_ref, boundary_name = None, None, None
    if boundary_mode == 'kml':
        upload = request.files.get('kml')
        try:
            geom = rk.parse_kml(upload.read() if upload else b'')
        except rk.BoundaryFileError as exc:
            return jsonify({'error': _('Файл не містить придатного полігона (%(e)s).', e=str(exc))}), 400
        boundary_geojson = rk.geometry_to_geojson(geom)
        boundary_name = (upload.filename or 'KML').rsplit('.', 1)[0][:120]
    elif boundary_mode == 'layer':
        boundary_ref = form.get('boundary_ref', '')
        if rk._parse_ref(boundary_ref) is None or not rk.geodata_available(current_app):
            return jsonify({'error': _('Невідомі межі.')}), 400

    threshold = ga.clamp_threshold(form.get('threshold', ga.DEFAULT_THRESHOLD))
    species_condition, species_params = _species_condition()
    verified_only = form.get('verified_only') == '1'
    min_detections = report_pam.clamp_min_detections(form.get('min_detections'))
    exact_coords = pam_access.can_manage_institutions(current_user, [inst.id])
    compare = form.get('compare') == '1'
    compare_from = form.get('compare_from', type=int)
    if verified_only:
        with get_pam_engine().connect() as conn:
            n_days, _n_species, days_any = report_pam.count_verified(
                conn, inst.id, start, end, species_condition, species_params,
                min_detections=min_detections)
        if n_days == 0 and days_any:
            return jsonify({'error': _('Підтверджені верифікаторами детекції є, але жоден вид не має їх стільки, скільки задано повзунком (%(n)s). Зменште мінімум детекцій.', n=min_detections),
                            'no_verified': True}), 409
        if n_days == 0:
            return jsonify({'error': _('За обраний період немає жодної детекції, підтвердженої верифікаторами, тож звіт з галочкою «Лише верифіковані дані» був би порожнім.'),
                            'no_verified': True}), 409
    lang = 'en' if g.lang_code == 'en' else 'uk'
    store = _store()
    job_id = store.create(current_user.id, meta={'institution_id': inst.id})
    inst_name = _inst_name(inst, lang)
    inst_id = inst.id
    filename = (f"PAM_report_{rk.safe_filename(inst.code or inst.name_en or str(inst.id))}_"
                f"{start.isoformat()}_{end.isoformat()}{'_verified' if verified_only else ''}")
    store.update(job_id, filename=filename + '.docx')
    app = current_app._get_current_object()
    user_agent = app.config.get('REPORT_TILE_USER_AGENT', 'biomon-report/1.0 (+https://biomon.app)')
    tile_dir = os.path.join(app.instance_path, 'report_tiles')

    def build(progress):
        boundary, name = None, boundary_name
        if boundary_ref:
            boundary, name = rk.load_boundary(app, boundary_ref)
        elif boundary_geojson:
            boundary = rk.geometry_from_geojson(boundary_geojson)
        progress(5)
        with get_pam_engine().connect() as conn:
            report = report_pam.collect(
                conn, inst_id, start, end, threshold=threshold, verified_only=verified_only,
                min_detections=min_detections, exact_coords=exact_coords,
                compare=compare, compare_from=compare_from,
                species_condition=species_condition, species_params=species_params,
                score_sql=_confidence_value_sql(), score_filter_sql=_confidence_filter_sql())
            cond, cond_params = report_pam._inst_condition(inst_id)
            try:
                todo = report_todo.collect(conn, report, cond, cond_params, start, end)
            except Exception as exc:      # a helper file must not cost the report
                app.logger.error(f"Report to-do list failed: {exc}", exc_info=True)
                todo = None
        # Known only now: the switch may be on with nothing to compare with.
        years = report['compare']['years'] if report.get('compare') else None
        store.update(job_id, filename=filename + (
            f"_years_{years[0]['start'].year}-{years[-1]['start'].year}" if years else '_single_period') + '.docx')
        progress(25)
        tiles = rk.TileFetcher(tile_dir, user_agent,
                               enabled=app.config.get('REPORT_BASEMAP', True))
        report_pam.write_docx(report, store.output_path(job_id), lang=lang,
                              institution_name=inst_name, start=start, end=end,
                              boundary=boundary, boundary_name=name, tiles=tiles,
                              progress=progress, threshold=threshold)
        if todo is not None:
            report_todo.write_docx(todo, store.output_path(job_id, 'todo'), lang=lang,
                                   institution_name=inst_name, start=start, end=end)
            store.update(job_id, todo=True)

    rk.run_job(app, store, job_id, build)
    return jsonify({'job_id': job_id}), 202


def _own_job(job_id):
    state = _store().read(job_id)
    if state is None or state.get('user_id') != current_user.id:
        return None
    return state


@pam_bp.route('/<lang_code>/pam/api/report/status/<job_id>')
def api_pam_report_status(lang_code, job_id):
    return _guard(_report_status)(lang_code, job_id)


def _report_status(lang_code, job_id):
    state = _own_job(job_id)
    if state is None:
        return jsonify({'error': 'not found'}), 404
    return jsonify({k: state.get(k) for k in ('status', 'progress', 'message', 'todo')})


@pam_bp.route('/<lang_code>/pam/api/report/download/<job_id>')
def api_pam_report_download(lang_code, job_id):
    return _guard(_report_download)(lang_code, job_id)


def _report_download(lang_code, job_id):
    state = _own_job(job_id)
    store = _store()
    kind = 'todo' if request.args.get('file') == 'todo' else ''
    path = store.output_path(job_id, kind) if state else None
    if state is None or state.get('status') != 'done' or not os.path.exists(path):
        abort(404)
    name = state.get('filename') or 'report.docx'
    if kind:
        name = 'TODO_' + name
    return send_file(path, as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
