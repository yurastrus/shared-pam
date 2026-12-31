# SPDX-License-Identifier: AGPL-3.0-only
from flask import render_template, request, jsonify, current_app, g, flash, redirect, url_for, send_from_directory, abort, Response, send_file
from flask_login import login_required, current_user
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException
import traceback
from sqlalchemy import text
import os
import math
import re
import threading
from collections import defaultdict
import pandas as pd
from .pam_upload_utils import process_zip_archive, get_upload_statistics
from .pam_import_utils import (IMPORTERS, THRESHOLD_MODES, THRESHOLD_SPECIES, PAMImportProcessor,
                               has_species_thresholds)
from .pam_segment_sampling import (
    run_stratified_sample, save_and_register_segment, clean_window_start,
    get_earliest_recording_year, SAMPLE_CLIP_SHIFTS, DEFAULT_SAMPLE_CLIP,
    build_segment_filename, _location_token, EARLIEST_YEAR_FLOOR, MAX_SAMPLE_PER_SPECIES,
)
from app.utils.decorators import role_required
from . import pam_bp
from .domain import _
from . import access as pam_access
from .coord_privacy import CoordView, shown as shown_coords
from . import service_forecast
from . import classifier_versions
from . import deployment_photos
from .audio_routes import can_open_audio_upload
from . import segment_comments
from . import verification_priorities as pam_priorities
from .ecoregions import (ScopeSelection, all_ecoregions, code_for_institutions,
                         ecoregions_of_locations, selection_condition, split_selection)
from .utils import get_pam_db_connection, get_pam_engine, generate_spectrogram_image, get_occurrence_data, get_institution_filter, get_models_list, get_reference_model_id
import io
import csv
from app.models import User, Institution
from datetime import datetime, timedelta, date, timezone
from dateutil.relativedelta import relativedelta
from .pam_evaluation_utils import get_species_logistic_data
from .segment_selection import clean_method
from .spectro_view import sample_rate_of


def _parse_id_list(raw):
    """Parse a 'comma,separated,ints' query param into a list[int] (empty on none)."""
    if not raw:
        return []
    return [int(x) for x in str(raw).split(',') if x.strip().lstrip('-').isdigit()]


def _dashboard_institution_filter():
    """Resolve the dashboard selection to the existing PAM institution filter."""
    institution_ids = request.args.get('institution_id', '')
    regions = [r for r in request.args.getlist('ecoregion') if r.strip()]
    if not regions:
        return institution_ids
    # Since 2026-12-16 a region selects the locations standing in it
    # (locations.ecoregion_code), not the institutions whose home region it is.
    return ScopeSelection(tuple(_parse_id_list(institution_ids)), tuple(regions))


def _dashboard_ecoregions(conn, lang_code, access_sql='TRUE', params=None, date_filter=''):
    """Regions that have a location with visible PAM recordings (in the period)."""
    return ecoregions_of_locations(conn, lang_code, f"""{access_sql} AND EXISTS (
        SELECT 1 FROM recordings r WHERE r.location_id = l.location_id {date_filter})""",
        params)


def _optional_int(value):
    """int(value), or None when the client omitted / blanked the field.

    An absent filter and a garbage filter both mean "do not filter" here: the
    callers validate the resulting range themselves, so a silent None can never
    widen a bound past what the caller checks.
    """
    if value is None or value == '':
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_float(value):
    """float(value), or None when the client omitted / blanked the field."""
    if value is None or value == '':
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _optional_date(value):
    """date from 'YYYY-MM-DD', or None when omitted / blank.

    Unlike the numeric helpers, garbage raises ValueError: a mistyped date
    silently dropped would widen the sample to the whole archive.
    """
    if value is None or value == '':
        return None
    return date.fromisoformat(str(value).strip())


def _parse_ts_arg(raw):
    """An ISO-8601 timestamp from a query string, or None.

    Tolerates the two ways a URL mangles one: a bare ``+00:00`` offset arrives
    as a space when the caller forgot to percent-encode the plus, and ``Z`` is
    not accepted by ``fromisoformat`` before Python 3.11. A value that still
    cannot be parsed raises ValueError, which the callers turn into a 400 --
    never a 500 with a psycopg2 traceback in it.
    """
    if not raw:
        return None
    text_value = str(raw).strip().replace(' ', '+')
    if text_value.endswith('Z'):
        text_value = text_value[:-1] + '+00:00'
    parsed = datetime.fromisoformat(text_value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


MAX_WINDOWS = 300


def _parse_windows_arg(raw):
    """A list of exact windows, one location each: ``LOC@FROM/TO;LOC@FROM/TO``.

    Lets one link stand for many windows (e.g. a site-level truth set of a
    study: dozens of site-weeks) on the segment-window cutter and in the
    verification queue, instead of one link per window. Returns ``[]`` when
    absent, so every existing single-window link behaves exactly as before.
    Each item is ``(location_id, from_ts, to_ts)``; the timestamps go through
    ``_parse_ts_arg``. A malformed item, a reversed window or more than
    ``MAX_WINDOWS`` items raise ValueError (the callers answer 400).
    """
    if not raw:
        return []
    items = [part.strip() for part in str(raw).split(';') if part.strip()]
    if len(items) > MAX_WINDOWS:
        raise ValueError('Too many windows')
    windows = []
    for item in items:
        loc, sep, span = item.partition('@')
        start, sep2, end = span.partition('/')
        if not sep or not sep2 or not loc.strip().isdigit():
            raise ValueError('Invalid window')
        from_ts, to_ts = _parse_ts_arg(start), _parse_ts_arg(end)
        if from_ts is None or to_ts is None or to_ts <= from_ts:
            raise ValueError('Invalid window')
        windows.append((int(loc), from_ts, to_ts))
    return windows


def _segment_access_sql(seg_alias='seg'):
    """(SQL condition, params) restricting segments to what the current user may
    see — the ACCESS baseline, always applied (not just the optional UI filter).

    The rule matches get_institution_filter() and the camera-traps module:

    * admin — unrestricted (``TRUE``);
    * anyone else — segments recorded on a PUBLIC location
      (``locations.visibility_level = 0``) plus those on locations belonging to
      one of the user's institutions.

    Public locations are part of the baseline because self-registered verifiers
    are approved with no institution attached: the public pool is exactly what
    their approval grants (see app/utils/registration.py in biomon).

    Segments with no recording link cannot be attributed to a location, so they
    stay invisible to non-admins (fail closed).
    """
    return segment_access_sql_for(current_user, seg_alias)


def segment_access_sql_for(user, seg_alias='seg'):
    """The rule of :func:`_segment_access_sql` for an explicit ``user``.

    Outside a request (the weekly reminder in app/pam/notifications.py) there is
    no ``current_user``; the reminder must count exactly what the person would
    see on the verification page, so both share this one function.
    """
    if pam_access.is_admin(user):
        return "TRUE", {}
    inst_ids = pam_access.allowed_institution_ids(user)

    public_cond = (f"EXISTS (SELECT 1 FROM recordings r_pub "
                   f"JOIN locations l_pub ON l_pub.location_id = r_pub.location_id "
                   f"WHERE r_pub.recording_id = {seg_alias}.recording_id "
                   f"AND l_pub.visibility_level = 0)")
    if not inst_ids:
        return public_cond, {}

    # One EXISTS, not "public OR own": Postgres turns it into a single join, while
    # an OR of two makes it read all recordings twice (0.8 s against 0.26 s).
    return (f"EXISTS (SELECT 1 FROM recordings r_acc "
            f"WHERE r_acc.recording_id = {seg_alias}.recording_id "
            f"AND r_acc.location_id IN (SELECT l_pub.location_id FROM locations l_pub "
            f"WHERE l_pub.visibility_level = 0 OR EXISTS (SELECT 1 FROM location_institutions li_acc "
            f"WHERE li_acc.location_id = l_pub.location_id "
            f"AND li_acc.institution_id = ANY(:access_inst_ids))))"), {"access_inst_ids": inst_ids}


def has_pam_export_access():
    """True if the current user may export PAM data at all.

    Two conditions, matching the camera-traps module and EXPORT_ROLES in
    app/admin/services.py: the 'analyst' privilege level (analyst / manager /
    admin via the role hierarchy) AND at least one institution flagged
    can_export. Admin is unrestricted and needs no institution link.
    """
    if not current_user.is_authenticated:
        return False
    if current_user.has_role('admin'):
        return True
    return current_user.has_role('analyst') and bool(pam_access.export_institution_ids(current_user))


# --- PAM MODULE STATIC FILES ---
@pam_bp.route('/<lang_code>/pam-static/<path:filename>')
def serve_pam_static(lang_code, filename):
    static_dir = os.path.join(os.path.dirname(__file__), 'static')
    return send_from_directory(static_dir, filename)


@pam_bp.route('/<lang_code>/pam')
def pam_home(lang_code):
    """PAM hub landing page with three sections: Verification / Analytics / Management."""
    g.lang_code = lang_code
    from .report_routes import can_open_report
    auth = current_user.is_authenticated
    return render_template(
        'pam_home.html',
        # pam_verifier (manager implies it). Asked alone so a verifier role that
        # waits for a signed agreement hides the cards: 'manager' in the same
        # call would match on its own (2026-12-14). The verification pages need
        # pam_verifier anyway; legacy roles (fzs_user, ...) never opened them.
        can_verifier=auth and current_user.has_role('pam_verifier'),
        # Manager cards only for someone who manages at least one institution
        # in PAM; the role alone, with nothing to manage, shows nothing.
        is_manager=auth and pam_access.manages_any(current_user),
        is_admin=auth and current_user.has_role('admin'),
        can_upload_audio=can_open_audio_upload(current_user),
        can_export=has_pam_export_access(),
        can_report=can_open_report(current_user),
    )

@pam_bp.route('/<lang_code>/pam/admin')
@login_required
@role_required('admin')
def pam_admin(lang_code):
    """PAM admin hub: a single page for service actions (biotope auto-assign, …)."""
    g.lang_code = lang_code
    gee_available = False
    radius_default, top_n_default = 100, 3
    try:
        from .biotope_autoassign import (
            gee_landcover_available, DEFAULT_RADIUS_M, DEFAULT_TOP_N,
        )
        gee_available = gee_landcover_available()
        radius_default, top_n_default = DEFAULT_RADIUS_M, DEFAULT_TOP_N
    except Exception as e:
        current_app.logger.warning(f"PAM admin: cannot load biotope auto-assign context: {e}")

    # Counter of segments flagged for re-review — badge (as in camera traps).
    flagged_count = 0
    comments_count = 0
    segment_counts = None   # None = unknown: the page then shows no numbers
    conn = None
    try:
        conn = get_pam_db_connection()
        flagged_count = conn.execute(
            text("SELECT COUNT(*) FROM segments WHERE flagged")
        ).scalar() or 0
        comments_count = segment_comments.count_comments(conn)
        # The same conditions as the actions these numbers stand next to.
        row = conn.execute(text("""
            SELECT COUNT(*) AS active,
                   COUNT(*) FILTER (WHERE file_path LIKE '%.wav') AS wav,
                   COUNT(*) FILTER (WHERE status = 'completed' AND NOT flagged) AS cleanable
            FROM segments WHERE status != 'archived'
        """)).mappings().first()
        segment_counts = {k: int(row[k]) for k in ('active', 'wav', 'cleanable')}
    except Exception as e:
        current_app.logger.warning(f"PAM admin: cannot load segment counts: {e}")
    finally:
        if conn:
            conn.close()

    # Recalculation of BirdNET metrics lives here (moved from the evaluation
    # results page, 2026-12-14): species dropdown for the reference model and
    # the time of the last calculation.
    species_list, last_calculation = [], None
    try:
        from .pam_evaluation_utils import get_species_for_dropdown
        ref_model_id, _is_ref = _resolve_model_choice(None, models=get_models_list())
        species_list = get_species_for_dropdown(model_id=ref_model_id)
    except Exception as e:
        current_app.logger.warning(f"PAM admin: cannot load evaluation species: {e}")
    conn = None
    try:
        conn = get_pam_db_connection()
        last_calculation = conn.execute(
            text("SELECT MAX(calculated_at) FROM evaluation WHERE is_current = TRUE")
        ).scalar()
    except Exception as e:
        current_app.logger.warning(f"PAM admin: cannot load last evaluation time: {e}")
    finally:
        if conn:
            conn.close()

    return render_template(
        'pam_admin.html',
        species_list=species_list,
        last_calculation=last_calculation if hasattr(last_calculation, 'strftime') else None,
        gee_available=gee_available,
        biotope_autoassign_radius=radius_default,
        biotope_autoassign_top_n=top_n_default,
        flagged_count=flagged_count,
        comments_count=comments_count,
        segment_counts=segment_counts,
    )


# ── "Flag for re-review" (port of the camera-trap series flag) ───────────────
# A verifier marks the current segment on the verification page with an
# optional comment; the author and time are stored with it. An admin sees the
# list on /pam/admin/flagged and is the only one who may remove the flag: while
# it is on, cleanup_completed_verifications keeps the segment's audio and
# spectrogram even after consensus. The flag changes neither the status nor
# the queue nor analytics.

@pam_bp.route('/<lang_code>/api/verification/segment/<int:segment_id>/flag', methods=['POST'])
@login_required
@role_required('pam_verifier')
def api_flag_segment(lang_code, segment_id):
    """Flag a segment for re-review. note is optional."""
    note = ((request.get_json(silent=True) or {}).get('note')
            if request.is_json else request.form.get('note')) or ''
    note = str(note).strip()[:2000] or None
    conn = None
    try:
        conn = get_pam_db_connection()
        # Same access rule as voting: non-admins only flag their institutions' segments.
        acc_sql, acc_params = _segment_access_sql('seg')
        found = conn.execute(
            text(f"SELECT seg.id FROM segments seg WHERE seg.id = :sid AND {acc_sql}"),
            {"sid": segment_id, **acc_params}
        ).fetchone()
        if not found:
            return jsonify({'success': False, 'error': _('Сегмент не знайдено.')}), 404
        conn.execute(text("""
            UPDATE segments
               SET flagged = TRUE, flag_note = :note,
                   flagged_by = :user_id, flagged_at = CURRENT_TIMESTAMP
             WHERE id = :sid
        """), {"note": note, "user_id": current_user.id, "sid": segment_id})
        conn.commit()
        current_app.logger.info(f"Segment {segment_id} flagged by {current_user.username}")
        return jsonify({'success': True, 'message': _('Сегмент позначено на повторний розгляд.')})
    except Exception as e:
        if conn:
            conn.rollback()
        current_app.logger.error(f"Error flagging segment {segment_id}: {e}")
        return jsonify({'success': False, 'error': _('Помилка позначення сегмента.')}), 500
    finally:
        if conn:
            conn.close()


@pam_bp.route('/<lang_code>/pam/admin/flagged/<int:segment_id>/unflag', methods=['POST'])
@login_required
@role_required('admin')
def unflag_segment(lang_code, segment_id):
    """Remove the re-review flag. Admin only: while the flag is on, the
    completed-verification cleanup keeps the files, so removing it decides
    whether they may be deleted."""
    conn = None
    try:
        conn = get_pam_db_connection()
        updated = conn.execute(text("""
            UPDATE segments
               SET flagged = FALSE, flag_note = NULL, flagged_by = NULL, flagged_at = NULL
             WHERE id = :sid
        """), {"sid": segment_id}).rowcount
        conn.commit()
        if updated:
            flash(_('Позначку знято.'), 'success')
        else:
            flash(_('Сегмент не знайдено.'), 'danger')
    except Exception as e:
        if conn:
            conn.rollback()
        current_app.logger.error(f"Error unflagging segment {segment_id}: {e}")
        flash(_('Помилка зняття позначки.'), 'danger')
    finally:
        if conn:
            conn.close()
    return redirect(request.referrer or url_for('pam.pam_flagged_list', lang_code=lang_code))


@pam_bp.route('/<lang_code>/pam/admin/flagged')
@login_required
@role_required('admin')
def pam_flagged_list(lang_code):
    """Segments flagged for re-review (admin)."""
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        rows = conn.execute(text("""
            SELECT seg.id, seg.filename, seg.file_path, seg.status, seg.confidence_level,
                   seg.location_name, seg.recorded_date, seg.recorded_time,
                   seg.verification_count, seg.positive_verifications,
                   seg.flag_note, seg.flagged_by, seg.flagged_at,
                   s.scientific_name, s.common_name_uk, s.common_name_en,
                   l.location_name AS loc_name_uk, l.location_name_en AS loc_name_en
              FROM segments seg
              JOIN species s ON s.species_id = seg.species_id
              LEFT JOIN recordings r ON r.recording_id = seg.recording_id
              LEFT JOIN locations l ON l.location_id = r.location_id
             WHERE seg.flagged
             ORDER BY seg.flagged_at DESC NULLS LAST, seg.id DESC
        """)).mappings().fetchall()
    except Exception as e:
        current_app.logger.error(f"PAM flagged list: {e}")
        flash(_('Не вдалося завантажити позначені сегменти.'), 'danger')
        rows = []
    finally:
        if conn:
            conn.close()

    # Authors live in the main database.
    author_ids = {r['flagged_by'] for r in rows if r['flagged_by']}
    authors = {u.id: u.username for u in User.query.filter(User.id.in_(author_ids))} if author_ids else {}

    items = []
    for r in rows:
        common = r['common_name_en'] if lang_code == 'en' else r['common_name_uk']
        species = f"{common} ({r['scientific_name']})" if common else r['scientific_name']
        if lang_code == 'en':
            location = r['loc_name_en'] or r['loc_name_uk'] or r['location_name']
        else:
            location = r['loc_name_uk'] or r['location_name']
        items.append({
            'id': r['id'],
            'filename': r['filename'],
            'status': r['status'],
            'species': species,
            'location_name': location or '',
            'recorded_date': r['recorded_date'],
            'recorded_time': r['recorded_time'],
            'confidence_level': r['confidence_level'],
            'verification_count': r['verification_count'] or 0,
            'positive_verifications': r['positive_verifications'] or 0,
            'has_audio': bool(r['file_path']) and os.path.exists(r['file_path']),
            'flag_note': r['flag_note'],
            'flag_author': authors.get(r['flagged_by']),
            'flagged_at': r['flagged_at'],
        })
    return render_template('pam_flagged_list.html', items=items)


@pam_bp.route('/<lang_code>/pam/admin/run-analytics', methods=['POST'])
@login_required
@role_required('admin')
def pam_run_analytics(lang_code):
    from .analytics_job import start

    try:
        if start():
            return jsonify(status='running'), 202
        return jsonify(status='running'), 409
    except Exception:
        current_app.logger.exception("Could not start PAM analytics")
        return jsonify(status='unavailable'), 500


@pam_bp.route('/<lang_code>/pam/admin/analytics/status')
@login_required
@role_required('admin')
def pam_analytics_status(lang_code):
    from .analytics_job import get_status

    try:
        return jsonify(get_status())
    except Exception:
        current_app.logger.exception("Could not read PAM analytics status")
        return jsonify(status='unavailable'), 500


@pam_bp.route('/<lang_code>/pam/admin/biotopes/auto-assign', methods=['POST'])
@login_required
@role_required('admin')
def pam_biotope_auto_assign(lang_code):
    """Start background landcover → biotope assignment for PAM points.

    Returns 202/409/503 JSON. Additive only; guarded by GEE availability.
    """
    from .biotope_autoassign import (
        gee_landcover_available, start_async_assign, DEFAULT_RADIUS_M, DEFAULT_TOP_N,
    )

    wants_json = request.accept_mimetypes.best == 'application/json' \
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    if not gee_landcover_available():
        msg = ('Google Earth Engine недоступний на цьому сервері — '
               'автопризначення біотопів вимкнено.')
        if wants_json:
            return jsonify({'success': False, 'error': msg}), 503
        flash(msg, 'warning')
        return redirect(url_for('pam.pam_admin', lang_code=lang_code))

    payload = request.get_json(silent=True) or {}

    def _int_param(name, default, lo, hi):
        raw = request.form.get(name, payload.get(name))
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, val))

    radius_m = _int_param('radius_m', DEFAULT_RADIUS_M, 10, 5000)
    top_n = _int_param('top_n', DEFAULT_TOP_N, 1, 10)
    _raw_only = request.form.get('only_missing_locations',
                                 payload.get('only_missing_locations'))
    only_missing = str(_raw_only).strip().lower() in ('1', 'true', 'on', 'yes')

    try:
        current_app.logger.info(
            f"PAM biotope auto-assign triggered by {current_user.username} "
            f"(radius={radius_m}m, top_n={top_n}, only_missing={only_missing})"
        )
        started = start_async_assign(
            radius_m=radius_m, top_n=top_n, only_missing_locations=only_missing,
        )
        if started:
            if wants_json:
                return jsonify({'success': True, 'status': 'running',
                                'message': 'Автопризначення біотопів запущено у фоні.'}), 202
            flash('Автопризначення біотопів запущено у фоні. Статус оновиться на цій сторінці.', 'info')
        else:
            if wants_json:
                return jsonify({'success': False, 'status': 'running',
                                'message': 'Автопризначення біотопів вже виконується.'}), 409
            flash('Автопризначення біотопів вже виконується. Зачекайте завершення.', 'warning')
    except Exception as e:
        current_app.logger.error(f"PAM biotope auto-assign failed to start: {e}", exc_info=True)
        if wants_json:
            return jsonify({'error': 'Не вдалося запустити автопризначення біотопів.'}), 500
        flash('Не вдалося запустити автопризначення біотопів. Перевірте логи.', 'danger')

    return redirect(url_for('pam.pam_admin', lang_code=lang_code))


@pam_bp.route('/<lang_code>/pam/admin/biotopes/auto-assign/status', methods=['GET'])
@login_required
@role_required('admin')
def pam_biotope_auto_assign_status(lang_code):
    """Polling endpoint: current state of the background biotope assignment."""
    from .biotope_autoassign import get_autoassign_status
    try:
        return jsonify(get_autoassign_status()), 200
    except Exception as e:
        current_app.logger.exception(f"pam_biotope_auto_assign_status failed: {e}")
        return jsonify({'error': 'Помилка отримання статусу'}), 500


@pam_bp.route('/<lang_code>/pam/pam_detailed')
def pam_detailed(lang_code):
    """Render the acoustic monitoring dashboard page."""
    from .utils import get_available_species, get_models_list

    g.lang_code = lang_code

    try:
        species_list = get_available_species(lang_code)
        current_app.logger.info(f"Loaded {len(species_list)} species for dashboard")
    except Exception as e:
        current_app.logger.error(f"Error loading species list: {e}")
        species_list = []

    can_sample = pam_access.manages_any(current_user)
    sample_location_ids = None
    if can_sample and not pam_access.is_admin(current_user):
        sample_location_ids = []
        try:
            with get_pam_db_connection() as conn:
                sample_location_ids = _sample_managed_location_ids(conn)
        except Exception:
            current_app.logger.exception("Could not load PAM locations managed by the user")

    return render_template('pam_species_detailed.html', available_species=species_list,
                           models=get_models_list(),
                           can_sample=can_sample, sample_location_ids=sample_location_ids,
                           can_export=has_pam_export_access())

@pam_bp.route('/<lang_code>/pam/pam_overview')
def pam_overview(lang_code):
    """Render the overview page with ranked species table."""
    from .utils import get_models_list
    g.lang_code = lang_code
    return render_template('pam_overview.html', models=get_models_list())

@pam_bp.route('/<lang_code>/pam/verification/upload')
@login_required 
@role_required('manager')
def verification_upload(lang_code):
    """Render the ZIP archive upload page for audio segments."""
    g.lang_code = lang_code
    
    current_app.logger.info("Loading verification upload page...")
    
    try:
        current_app.logger.info("Attempting to get upload statistics...")
        stats = get_upload_statistics()
        current_app.logger.info(f"Statistics loaded successfully: {stats}")
        
        max_upload_size = current_app.config.get('PAM_MAX_UPLOAD_SIZE', 700 * 1024 * 1024)
        max_upload_size_mb = max_upload_size // (1024 * 1024)

        current_app.logger.info(f"PAM_MAX_UPLOAD_SIZE from config: {current_app.config.get('PAM_MAX_UPLOAD_SIZE')}")
        current_app.logger.info(f"max_upload_size calculated: {max_upload_size}")
        current_app.logger.info(f"max_upload_size_mb calculated: {max_upload_size_mb}")

        return render_template('pam_verification_upload.html', 
                            stats=stats,
                            max_upload_size=max_upload_size,
                            max_upload_size_mb=max_upload_size_mb)
        
    except Exception as e:
        current_app.logger.error(f"Error loading verification upload page: {e}")
        current_app.logger.error(f"Exception type: {type(e)}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        
        # Try with empty stats.
        current_app.logger.info("Trying with empty stats...")
        try:
            empty_stats = {
                'total_segments': 0,
                'status_counts': {},
                'species_counts': {}
            }
            return render_template('pam_verification_upload.html', stats=empty_stats)
        except Exception as template_error:
            current_app.logger.error(f"Template error: {template_error}")
            flash('Помилка завантаження сторінки.', 'danger')
            return redirect(url_for('pam.pam_home', lang_code=lang_code))

@pam_bp.route('/<lang_code>/pam/verification/upload/process', methods=['POST'])
@login_required
@role_required('manager')
def process_verification_upload(lang_code):
    """Process ZIP archive uploads containing audio segments."""
    g.lang_code = lang_code
    
    try:
        current_app.logger.info(f"Upload process started by user {current_user.username}")
        
        # Inspect request contents.
        current_app.logger.info(f"Files in request: {request.files.keys()}")
        current_app.logger.info(f"Form data: {request.form.keys()}")
        
        # Check the request contains a file.
        if 'zip_file' not in request.files:
            current_app.logger.error("No zip_file in request.files")
            return jsonify({'success': False, 'error': 'Файл не надано'}), 400
            
        zip_file = request.files['zip_file']
        current_app.logger.info(f"Received file: {zip_file.filename}")
        
        if zip_file.filename == '':
            current_app.logger.error("Empty filename")
            return jsonify({'success': False, 'error': 'Файл не вибрано'}), 400
            
        if not zip_file.filename.lower().endswith('.zip'):
            current_app.logger.error(f"Invalid file extension: {zip_file.filename}")
            return jsonify({'success': False, 'error': 'Тільки ZIP файли дозволені'}), 400
        
        # Check file size against config limit.
        content_length = request.content_length
        max_size = current_app.config.get('PAM_MAX_UPLOAD_SIZE', 100 * 1024 * 1024)
        max_size_mb = max_size // (1024 * 1024)
        
        if content_length and content_length > max_size:
            current_app.logger.error(f"File too large: {content_length} bytes, max allowed: {max_size}")
            return jsonify({
                'success': False, 
                'error': f'Файл занадто великий (максимум {max_size_mb}MB)'
            }), 400
        
        current_app.logger.info(f"Content length: {content_length}, max allowed: {max_size}")
        
        upload_dir = current_app.config.get('PAM_UPLOAD_PATH')
        
        if not upload_dir:
            # Fallback if PAM_UPLOAD_PATH is not configured.
            upload_dir = os.path.join(current_app.instance_path, 'uploads', 'pam_segments')
            current_app.logger.warning(f"PAM_UPLOAD_PATH not configured, using fallback: {upload_dir}")
        
        # Create upload directory if missing.
        try:
            os.makedirs(upload_dir, exist_ok=True)
            current_app.logger.info(f"Using upload directory: {upload_dir}")
        except OSError as e:
            current_app.logger.error(f"Failed to create upload directory {upload_dir}: {e}")
            return jsonify({
                'success': False, 
                'error': 'Помилка створення директорії для завантаження'
            }), 500
                
        # Process the ZIP archive.
        current_app.logger.info("Starting ZIP archive processing")
        stats = process_zip_archive(zip_file, upload_dir)
        
        current_app.logger.info(f"ZIP archive processed successfully. Stats: {stats}")
        
        return jsonify({
            'success': True,
            'message': 'Архів успішно оброблено',
            'stats': stats
        }), 200
        
    except ValueError as e:
        # Intentional user-facing validation messages from pam_upload_utils.
        current_app.logger.error(f"ZIP archive validation error: {e}")
        return jsonify({
            'success': False,
            'error': f'Помилка обробки архіву: {str(e)}'
        }), 400
    except Exception as e:
        current_app.logger.error(f"Error processing ZIP archive: {e}")
        current_app.logger.error(f"Traceback: {traceback.format_exc()}")
        return jsonify({
            'success': False,
            'error': 'Помилка обробки архіву'
        }), 500

@pam_bp.route('/<lang_code>/pam/verification/segments')
@login_required
@role_required('pam_verifier')
def verification_segments(lang_code):
    """Render the uploaded segments page with filter controls."""
    g.lang_code = lang_code
    
    current_app.logger.info("Loading verification segments page...")
    
    conn = None
    try:
        current_app.logger.info("Attempting to connect to PAM database...")
        conn = get_pam_db_connection()
        current_app.logger.info("PAM database connected successfully")
        
        current_app.logger.info("Fetching species for filter...")
        species_for_filter = conn.execute(text("""
            SELECT DISTINCT s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en
            FROM species s
            JOIN segments seg ON s.species_id = seg.species_id
            ORDER BY s.scientific_name
        """)).fetchall()
        
        current_app.logger.info(f"Found {len(species_for_filter)} species for filter")
        
        species_list = []
        for species in species_for_filter:
            display_name = species[1]  # scientific_name
            if lang_code == 'uk' and species[2]:  # common_name_uk
                display_name = f"{species[2]} ({species[1]})"
            elif lang_code == 'en' and species[3]:  # common_name_en
                display_name = f"{species[3]} ({species[1]})"
                
            species_list.append({
                'id': species[0],
                'name': display_name
            })
        
        current_app.logger.info(f"Prepared {len(species_list)} species for template")
        return render_template('pam_verification_segments.html', 
                             available_species=species_list)
        
    except Exception as e:
        current_app.logger.error(f"Error loading segments page: {e}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        flash('Помилка завантаження сторінки сегментів.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/pam/verification/verifiers')
@login_required
@role_required('pam_verifier')
def verification_verifiers(lang_code):
    """Full leaderboard of segment verifiers with rolling-window statistics.

    PAM analogue of the camera-traps ``contributors`` page. For every user who
    has cast at least one segment verification, show how many verifications they
    made today / in the last 7 days / month / year / all time (windows anchored
    to ``verified_at``, i.e. when the vote was cast). Optional species / status
    filters mirror the "Топ верифікаторів (за фільтром)" block on the segments
    page. Usernames (full names for managers) come from the main application DB.
    """
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()

        # --- Species filter dropdown (segments that actually have verifications) ---
        species_for_filter = conn.execute(text("""
            SELECT DISTINCT s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en
            FROM species s
            JOIN segments seg ON s.species_id = seg.species_id
            ORDER BY s.scientific_name
        """)).fetchall()
        species_list = []
        for sp in species_for_filter:
            display_name = sp[1]
            if lang_code == 'uk' and sp[2]:
                display_name = f"{sp[2]} ({sp[1]})"
            elif lang_code == 'en' and sp[3]:
                display_name = f"{sp[3]} ({sp[1]})"
            species_list.append({'id': sp[0], 'name': display_name})

        selected_species_id = request.args.get('species_id', type=int)
        selected_status = request.args.get('status', 'all')

        # --- Rolling window boundaries anchored to the start of today ---
        today = date.today()
        start_today = datetime.combine(today, datetime.min.time())
        start_week = datetime.combine(today - timedelta(days=6), datetime.min.time())
        start_month = datetime.combine(today - relativedelta(months=1), datetime.min.time())
        start_year = datetime.combine(today - relativedelta(years=1), datetime.min.time())

        conditions = []
        params = {
            'start_today': start_today,
            'start_week': start_week,
            'start_month': start_month,
            'start_year': start_year,
        }
        if selected_species_id:
            conditions.append("seg.species_id = :species_id")
            params['species_id'] = selected_species_id
        if selected_status != 'all':
            conditions.append("seg.status = :status")
            params['status'] = selected_status
        where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""

        rows = conn.execute(text(f"""
            SELECT
                sv.user_id,
                COUNT(*) FILTER (WHERE sv.verified_at >= :start_today) AS d_today,
                COUNT(*) FILTER (WHERE sv.verified_at >= :start_week)  AS d_week,
                COUNT(*) FILTER (WHERE sv.verified_at >= :start_month) AS d_month,
                COUNT(*) FILTER (WHERE sv.verified_at >= :start_year)  AS d_year,
                COUNT(*) AS total
            FROM segment_verifications sv
            JOIN segments seg ON sv.segment_id = seg.id
            {where_clause}
            GROUP BY sv.user_id
            ORDER BY total DESC
        """), params).fetchall()

        # --- Resolve names from the main application database ---
        verifiers = []
        if rows:
            is_manager = current_user.is_authenticated and current_user.has_role('manager')
            user_ids = [r[0] for r in rows]
            users = User.query.filter(User.id.in_(user_ids)).all()
            if is_manager:
                name_map = {u.id: (u.full_name or u.username) for u in users}
            else:
                name_map = {u.id: u.username for u in users}
            for r in rows:
                verifiers.append({
                    'name': name_map.get(r[0], f'User #{r[0]}'),
                    'd_today': r[1] or 0,
                    'd_week': r[2] or 0,
                    'd_month': r[3] or 0,
                    'd_year': r[4] or 0,
                    'total': r[5] or 0,
                })

        return render_template(
            'pam_verifiers.html',
            verifiers=verifiers,
            available_species=species_list,
            selected_species_id=selected_species_id,
            selected_status=selected_status,
        )
    except Exception as e:
        current_app.logger.error(f"Error loading verifiers leaderboard: {e}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        flash('Помилка завантаження рейтингу верифікаторів.', 'danger')
        return redirect(url_for('pam.verification_segments', lang_code=lang_code))
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/pam/verification/priorities')
@login_required
@role_required('pam_verifier')
def verification_priorities(lang_code):
    """Recommend one actionable segment per species and show archive totals."""
    g.lang_code = lang_code
    VERIFIED_THRESHOLD = 250  # verified-segment count for the green (done) flag
    conn = None
    try:
        conn = get_pam_db_connection()
        rows = conn.execute(text("""
            SELECT
                s.species_id,
                s.scientific_name,
                s.common_name_uk,
                s.common_name_en,
                s.class      AS class_name,
                s.order_rank AS order_name,
                s.family     AS family_name,
                s.genus      AS genus_name,
                s.redbook2021,
                COALESCE(seg.total_segments, 0)     AS total_segments,
                COALESCE(seg.verified_segments, 0)  AS verified_segments,
                COALESCE(seg.consensus_segments, 0) AS consensus_segments,
                COALESCE(d.detection_count, 0)      AS detection_count
            FROM species s
            LEFT JOIN (
                SELECT species_id,
                       COUNT(id)                                              AS total_segments,
                       SUM(CASE WHEN verification_count >= 1 THEN 1 ELSE 0 END) AS verified_segments,
                       SUM(CASE WHEN verification_count >= 2 AND status IN ('completed', 'archived')
                                THEN 1 ELSE 0 END) AS consensus_segments
                FROM segments
                GROUP BY species_id
            ) seg ON seg.species_id = s.species_id
            LEFT JOIN (
                SELECT species_id, COUNT(*) AS detection_count
                FROM detections
                GROUP BY species_id
            ) d ON d.species_id = s.species_id
            WHERE seg.species_id IS NOT NULL OR d.species_id IS NOT NULL
        """)).fetchall()

        is_admin = pam_access.is_admin(current_user)
        roles = pam_access.role_names(current_user)
        is_verifier = current_user.is_authenticated and current_user.has_role('pam_verifier')
        recommended = {}
        if is_verifier:
            acc_sql, acc_params = _segment_access_sql('seg')
            ranked = pam_priorities.recommendations(conn, acc_sql, {
                **acc_params, 'user_id': current_user.id, 'is_admin': is_admin, 'roles': roles,
            })
            recommended = {rec.species_id: (position, rec) for position, rec in enumerate(ranked)}

        managed_ids = [] if is_admin else pam_access.manage_institution_ids(current_user)
        cut_candidate_ids = [r.species_id for r in rows if r.detection_count]
        cuttable_ids = set(cut_candidate_ids) if is_admin else set()
        if managed_ids and cut_candidate_ids:
            cuttable_ids = set(conn.execute(text("""
                SELECT s.species_id
                FROM species s
                WHERE s.species_id = ANY(:species_ids)
                  AND (s.required_role IS NULL OR s.required_role = ANY(:roles))
                  AND EXISTS (
                      SELECT 1
                      FROM detections d
                      JOIN recordings r ON r.recording_id = d.recording_id
                      JOIN location_institutions li ON li.location_id = r.location_id
                      WHERE d.species_id = s.species_id
                        AND li.institution_id = ANY(:managed_ids)
                  )
            """), {
                'species_ids': cut_candidate_ids,
                'managed_ids': managed_ids,
                'roles': roles,
            }).scalars().all())

        species_rows = []
        for r in rows:
            position, rec = recommended.get(r.species_id, (len(recommended), None))
            if lang_code == 'en' and r.common_name_en:
                common = r.common_name_en
            elif r.common_name_uk:
                common = r.common_name_uk
            else:
                common = ''
            species_rows.append({
                'species_id': r.species_id,
                'scientific_name': r.scientific_name,
                'common_name': common,
                'search_names': [name for name in (
                    r.scientific_name, r.common_name_uk, r.common_name_en,
                ) if name],
                'class_name': r.class_name or '',
                'order_name': r.order_name or '',
                'family_name': r.family_name or '',
                'genus_name': r.genus_name or '',
                'total_segments': int(r.total_segments or 0),
                'detection_count': int(r.detection_count or 0),
                'verified_segments': int(r.verified_segments or 0),
                'is_redbook': r.redbook2021 is not None,
                'consensus_segments': int(r.consensus_segments or 0),
                'priority_position': position,
                'recommendation': rec,
                'can_cut_segments': r.species_id in cuttable_ids,
            })

        species_rows.sort(key=lambda r: (
            r['priority_position'],
            r['verified_segments'],
            r['verified_segments'] == 0 and not r['is_redbook'],
            -r['detection_count'] if r['verified_segments'] == 0 else 0,
            r['class_name'], r['order_name'], r['family_name'], r['genus_name'],
            r['scientific_name'],
        ))

        return render_template('pam_verification_priorities.html',
                               species_rows=species_rows,
                               verified_threshold=VERIFIED_THRESHOLD,
                               priority_confidence=pam_priorities.PRIORITY_CONFIDENCE,
                               show_recommendations=is_verifier,
                               show_actions=is_verifier or bool(cuttable_ids))
    except Exception as e:
        current_app.logger.error(f"Error loading verification priorities: {e}")
        current_app.logger.error(traceback.format_exc())
        flash('Помилка завантаження сторінки пріоритетів верифікації.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))
    finally:
        if conn:
            conn.close()


@pam_bp.route('/<lang_code>/pam/verification/verify')
@login_required
@role_required('pam_verifier')
def verification_interface(lang_code):
    """Render the audio segment verification interface."""
    g.lang_code = lang_code
    
    current_app.logger.info("Loading verification interface page...")
    
    conn = None
    try:
        current_app.logger.info("Attempting to connect to PAM database...")
        conn = get_pam_db_connection()
        current_app.logger.info("PAM database connected successfully")
        
        current_app.logger.info("Fetching species with pending segments...")
        # ACCESS baseline: non-admins only see species with pending segments in
        # their own institutions.
        acc_sql, acc_params = _segment_access_sql('seg')
        species_query = f"""
            SELECT DISTINCT s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en,
                   s.class AS class_name, s.order_rank AS order_name, s.family AS family_name
            FROM species s
            JOIN segments seg ON s.species_id = seg.species_id
            WHERE seg.status = 'pending' AND {acc_sql}
            ORDER BY s.scientific_name
        """

        species_data = conn.execute(text(species_query), acc_params).fetchall()
        current_app.logger.info(f"Found {len(species_data)} species with pending segments")
        
        species_list = []
        for species in species_data:
            display_name = species[1]  # scientific_name
            if lang_code == 'uk' and species[2]:  # common_name_uk
                display_name = f"{species[2]} ({species[1]})"
            elif lang_code == 'en' and species[3]:  # common_name_en
                display_name = f"{species[3]} ({species[1]})"
                
            species_list.append({
                'id': species[0],
                'name': display_name
            })
        
        current_app.logger.info(f"Prepared {len(species_list)} species for verification interface")

        taxonomy_options = {
            options_key: sorted({getattr(row, key) for row in species_data if getattr(row, key)})
            for key, _, options_key in VERIFICATION_TAXONOMY
        }

        # Institutions for the optional verification filter — only those that
        # actually have PENDING segments (so we never offer an institution that
        # yields an empty queue). Mirrors the cascade endpoint's institution
        # query. Non-admins are further restricted to their own institutions.
        # Since 2026-11-27 the list follows the same rule as every other PAM
        # page: public locations plus the user's own institutions (it used to
        # offer own institutions only, so volunteers got an empty list).
        access_cond, inst_params = _segment_access_sql('seg')
        inst_cond = ["seg.status = 'pending'", access_cond]
        institutions, locations = _verification_places(conn, lang_code, inst_cond, inst_params)

        # The verifier's saved spectrogram view (pam_db), so the first image
        # already uses it; None = nothing saved, the browser's copy or defaults apply.
        from .spectro_routes import load_user_settings
        spectro_settings = load_user_settings(conn, current_user.id)
        try:
            comments_enabled = segment_comments.comments_available(conn)
        except Exception:
            conn.rollback()
            comments_enabled = False

        return render_template('pam_verification_interface.html',
                             available_species=species_list,
                             institutions=institutions,
                             locations=locations,
                             max_queue_skips=pam_priorities.MAX_QUEUE_SKIPS,
                             spectro_settings=spectro_settings,
                             comments_enabled=comments_enabled,
                             max_comment_chars=segment_comments.MAX_COMMENT_CHARS,
                             **taxonomy_options)
        
    except Exception as e:
        current_app.logger.error(f"Error loading verification interface: {e}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        flash('Помилка завантаження інтерфейсу верифікації.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/pam/evaluation/results')
def evaluation_results(lang_code):
    """Render the BirdNET accuracy evaluation results page."""
    g.lang_code = lang_code
    from .pam_evaluation_utils import get_evaluation_summary, get_species_for_dropdown
    
    try:
        current_app.logger.info("=== STARTING EVALUATION RESULTS PAGE ===")
        current_app.logger.info(f"Language code: {lang_code}")
        
        # Which model's metrics to VIEW (default: BirdNET 2.4 reference). The
        # switcher only changes the view; recalculation always computes every
        # model. Invalid/absent → reference, so the page is unchanged by default.
        models = get_models_list()
        selected_model_id, _is_ref = _resolve_model_choice(
            request.args.get('model_id', type=int), models=models)

        current_app.logger.info("Calling get_evaluation_summary()...")
        summary = get_evaluation_summary(model_id=selected_model_id)
        species_list = get_species_for_dropdown(model_id=selected_model_id)

        current_app.logger.info(f"Summary received. Type: {type(summary)}")
        
        if summary:
            current_app.logger.info(f"Summary keys: {summary.keys()}")
            
            # Detailed inspection of the summary section.
            if 'summary' in summary:
                current_app.logger.info(f"Summary.summary keys: {summary['summary'].keys()}")
                current_app.logger.info(f"Last calculation value: {summary['summary'].get('last_calculation')}")
                current_app.logger.info(f"Last calculation type: {type(summary['summary'].get('last_calculation'))}")
            
            # Detailed inspection of top_species.
            if 'top_species' in summary:
                current_app.logger.info(f"Top species count: {len(summary['top_species'])}")
                for i, species in enumerate(summary['top_species']):
                    current_app.logger.info(f"Species {i}: {species}")
            
            # Detailed inspection of top_logistic_species.
            if 'top_logistic_species' in summary:
                current_app.logger.info(f"Top logistic species count: {len(summary['top_logistic_species'])}")
                for i, species in enumerate(summary['top_logistic_species']):
                    current_app.logger.info(f"Logistic species {i}: {species}")
        
        current_app.logger.info("Rendering template...")
        result = render_template('pam_evaluation_results.html', summary=summary,
                                 species_list=species_list, models=models,
                                 selected_model_id=selected_model_id)
        current_app.logger.info("Template rendered successfully")
        return result
        
    except Exception as e:
        current_app.logger.error(f"Error loading evaluation results: {e}")
        current_app.logger.error(f"Error type: {type(e).__name__}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        
        # Additional diagnostics — test PAM DB connectivity.
        try:
            from .utils import get_pam_db_connection
            current_app.logger.info("Testing PAM DB connection...")
            conn = get_pam_db_connection()
            current_app.logger.info("PAM DB connection successful")
            
            # Check that the evaluation table exists.
            result = conn.execute(text("SELECT COUNT(*) FROM evaluation")).fetchone()
            current_app.logger.info(f"Evaluation table record count: {result[0] if result else 'ERROR'}")
            
            conn.close()
            
        except Exception as db_error:
            current_app.logger.error(f"PAM DB connection error: {db_error}")
        
        flash('Помилка завантаження результатів оцінки.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))


def _read_model_mode():
    """Parse the dashboard model-switcher params (Task B) from the query string.

    Returns (mode, model_id) where mode is one of 'birdnet' (reference, default),
    'model' (a specific model_id), or 'combined' (best across all models). Anything
    invalid — or 'model' without a model_id — falls back to ('birdnet', None), so
    the default BirdNET behavior is preserved.
    """
    mode = request.args.get('mode', 'birdnet')
    if mode not in ('birdnet', 'model', 'combined'):
        mode = 'birdnet'
    model_id = request.args.get('model_id', type=int)
    if mode == 'model' and model_id is None:
        mode = 'birdnet'
    return mode, model_id


def _resolve_model_choice(requested_model_id, models=None, reference_id=None):
    """Validate a requested model_id against the catalogue; fall back to reference.

    Returns (model_id, is_reference). Anything invalid — an unknown id, or None —
    resolves to the BirdNET 2.4 reference model, so callers always get safe,
    behaviour-preserving defaults. ``is_reference`` is True when the resolved id
    is the reference model.
    """
    if models is None:
        models = get_models_list()
    if reference_id is None:
        reference_id = get_reference_model_id()
    valid_ids = {m['model_id'] for m in models}
    if requested_model_id is not None and requested_model_id in valid_ids:
        return requested_model_id, (requested_model_id == reference_id)
    return reference_id, True


@pam_bp.route('/<lang_code>/api/pam/get-plot-data')
def api_get_plot_data(lang_code):
    """API endpoint to fetch plot data (returns the full detections object)."""
    from .utils import get_available_species, get_filtered_detections
    
    try:
        species_name = request.args.get('species')
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        location_ids_str = request.args.get('locations', '')
        biotope_ids_str = request.args.get('biotopes', '')
        institution_id = _dashboard_institution_filter()
        location_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()] or None
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()] or None
        
        try:
            confidence = float(request.args.get('confidence', 0.75))
        except (ValueError, TypeError):
            confidence = 0.75

        if not species_name:
            return jsonify({'error': 'Species name is required.'}), 400

        allowed_species_rows = get_available_species(lang_code)
        allowed_species_values = [row['value'] for row in allowed_species_rows]
        if species_name not in allowed_species_values:
            return jsonify({'error': 'Access denied to this species.'}), 403
        
        mode, model_id = _read_model_mode()

        all_detections = get_filtered_detections(
            species_name=species_name,
            start_date=start_date,
            end_date=end_date,
            confidence=confidence,
            location_ids=location_ids,
            biotope_ids=biotope_ids,
            institution_id=institution_id,
            mode=mode, model_id=model_id
        )
        
        # Return one array of detection objects instead of separate lists.
        return jsonify({
            'species_name': species_name,
            'detections': all_detections
        })
    
    except Exception as e:
        current_app.logger.error(f"Error in get_plot_data: {e}")
        current_app.logger.error(traceback.format_exc())
        return jsonify({'error': 'Internal server error'}), 500

@pam_bp.route('/<lang_code>/api/pam/get-barchart-data')
def api_get_barchart_data(lang_code):
    """API endpoint to fetch bar chart data."""
    from .utils import get_available_species, get_daily_detection_counts
    
    try:
        species_name = request.args.get('species')
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        institution_id = _dashboard_institution_filter()
        location_ids_str = request.args.get('locations', '')
        biotope_ids_str = request.args.get('biotopes', '')
        location_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()] or None
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()] or None

        try:
            confidence = float(request.args.get('confidence', 0.75))
        except (ValueError, TypeError):
            confidence = 0.75

        if not species_name:
            return jsonify({'error': 'Species name is required.'}), 400

        allowed_species_rows = get_available_species(lang_code)
        allowed_species_values = [row['value'] for row in allowed_species_rows]
        if species_name not in allowed_species_values:
            return jsonify({'error': 'Access denied to this species.'}), 403
        
        mode, model_id = _read_model_mode()

        barchart_data = get_daily_detection_counts(
            species_name=species_name,
            start_date=start_date,
            end_date=end_date,
            confidence=confidence,
            location_ids=location_ids,
            biotope_ids=biotope_ids,
            institution_id=institution_id,
            mode=mode, model_id=model_id
        )
        
        return jsonify(barchart_data)
    
    except Exception as e:
        current_app.logger.error(f"Error in get_barchart_data: {e}")
        current_app.logger.error(traceback.format_exc())
        return jsonify({'error': 'Internal server error'}), 500

@pam_bp.route('/<lang_code>/api/pam/get-time-scatter-data')
def api_get_time_scatter_data(lang_code):
    """API endpoint for daily-activity scatter chart data."""
    from .utils import get_available_species, get_time_scatter_data
    
    try:
        species_name = request.args.get('species')
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        institution_id = _dashboard_institution_filter()
        location_ids_str = request.args.get('locations', '')
        biotope_ids_str = request.args.get('biotopes', '')
        location_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()] or None
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()] or None

        try:
            confidence = float(request.args.get('confidence', 0.75))
        except (ValueError, TypeError):
            confidence = 0.75

        current_app.logger.info(f"API call for time scatter data: species={species_name}, confidence={confidence}, start_date={start_date}, end_date={end_date}")

        if not species_name:
            return jsonify({'error': 'Species name is required.'}), 400

        allowed_species_rows = get_available_species(lang_code)
        allowed_species_values = [row['value'] for row in allowed_species_rows]
        if species_name not in allowed_species_values:
            return jsonify({'error': 'Access denied to this species.'}), 403
        
        mode, model_id = _read_model_mode()

        plot_data = get_time_scatter_data(
            species_name=species_name,
            start_date=start_date,
            end_date=end_date,
            confidence=confidence,
            location_ids=location_ids,
            biotope_ids=biotope_ids,
            institution_id=institution_id,
            mode=mode, model_id=model_id
        )
        
        current_app.logger.info(f"Returning time scatter data: {len(plot_data.get('detections', []))} detections, {len(plot_data.get('sun_times', []))} sun times")
        
        return jsonify(plot_data)
    
    except Exception as e:
        current_app.logger.error(f"Error in get_time_scatter_data: {e}")
        current_app.logger.error(traceback.format_exc())
        return jsonify({'error': 'Internal server error'}), 500

@pam_bp.route('/<lang_code>/api/pam/get-species-summary')
def api_get_species_summary(lang_code):
    """API endpoint to fetch overall species statistics."""
    from .utils import get_available_species, get_species_summary

    try:
        species_name = request.args.get('species')
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        institution_id = _dashboard_institution_filter()
        location_id = request.args.get('location_id')
        location_ids_str = request.args.get('locations', '')
        biotope_ids_str = request.args.get('biotopes', '')
        location_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()] or None
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()] or None
        
        try:
            confidence = float(request.args.get('confidence', 0.75))
        except (ValueError, TypeError):
            confidence = 0.75
        
        try:
            min_detections = int(request.args.get('min_detections', 1))
        except (ValueError, TypeError):
            min_detections = 1

        if not species_name:
            return jsonify({'error': 'Species name is required.'}), 400

        allowed_species_rows = get_available_species(lang_code)
        allowed_species_values = [row['value'] for row in allowed_species_rows]
        if species_name not in allowed_species_values:
            return jsonify({'error': 'Access denied to this species.'}), 403

        mode, model_id = _read_model_mode()

        summary = get_species_summary(
            species_name=species_name,
            start_date=start_date,
            end_date=end_date,
            confidence=confidence,
            location_id=location_id,
            location_ids=location_ids,
            biotope_ids=biotope_ids,
            min_detections=min_detections,
            institution_id=institution_id,
            mode=mode, model_id=model_id
        )

        return jsonify(summary)

    except Exception as e:
        current_app.logger.error(f"Error in get_species_summary: {e}")
        current_app.logger.error(traceback.format_exc())
        return jsonify({'error': 'Internal server error'}), 500

@pam_bp.route('/<lang_code>/api/pam/get-unique-points')
def api_get_unique_points(lang_code):
    """API endpoint to fetch unique species detection points."""
    from .utils import get_available_species, get_unique_detection_points

    try:
        species_name = request.args.get('species')
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        institution_id = _dashboard_institution_filter()
        location_ids_str = request.args.get('locations', '')
        biotope_ids_str = request.args.get('biotopes', '')
        location_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()] or None
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()] or None
        
        try:
            confidence = float(request.args.get('confidence', 0.75))
        except (ValueError, TypeError):
            confidence = 0.75
            
        try:
            min_detections = int(request.args.get('min_detections', 1))
        except (ValueError, TypeError):
            min_detections = 1

        if not species_name:
            return jsonify({'error': 'Species name is required.'}), 400

        allowed_species_rows = get_available_species(lang_code)
        allowed_species_values = [row['value'] for row in allowed_species_rows]
        if species_name not in allowed_species_values:
            return jsonify({'error': 'Access denied to this species.'}), 403

        mode, model_id = _read_model_mode()

        points = get_unique_detection_points(
            lang_code=lang_code,
            species_name=species_name,
            start_date=start_date,
            end_date=end_date,
            confidence=confidence,
            location_ids=location_ids,
            biotope_ids=biotope_ids,
            min_detections=min_detections,
            institution_id=institution_id,
            mode=mode, model_id=model_id
        )

        return jsonify(points)

    except Exception as e:
        current_app.logger.error(f"Error in get_unique_detection_points: {e}")
        current_app.logger.error(traceback.format_exc())
        return jsonify({'error': 'Internal server error'}), 500

@pam_bp.route('/<lang_code>/api/pam/get-filters-data')
def api_get_pam_filters_data(lang_code):
    """API endpoint to fetch filter data: institutions, biotopes, and locations."""
    return _pam_filters_data(lang_code)


def _pam_filters_data(lang_code, *, managed=False):
    conn = None
    try:
        conn = get_pam_db_connection()
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        params = {}
        date_filter = ""
        if start_date and end_date:
            date_filter = " AND r.datetime_start BETWEEN :start_date AND :end_date"
            params['start_date'] = start_date
            params['end_date'] = end_date

        # Base access rights.
        institution_condition = ""
        if managed:
            selected_inst_id = _dashboard_institution_filter()
            base_inst_condition, base_inst_params = _cooc_access()
            selected_condition, selected_params = _cooc_access(selected_inst_id)
            if not pam_access.is_admin(current_user):
                institution_condition = "AND i.id = ANY(:managed_filter_ids)"
                params['managed_filter_ids'] = pam_access.manage_institution_ids(current_user)
        else:
            selected_inst_id = _dashboard_institution_filter()
            user_inst_ids = pam_access.allowed_institution_ids(current_user)
            is_admin = pam_access.is_admin(current_user)
            base_inst_condition, base_inst_params = get_institution_filter(user_inst_ids, is_admin)
            selected_condition, selected_params = get_institution_filter(
                user_inst_ids, is_admin, selected_inst_id=selected_inst_id
            )
        # The base and selected scope may bind different institution lists.
        params.update(base_inst_params)
        scoped_params = {**params, **selected_params}

        # 1. Fetch institutions (cascade: depends only on dates and access rights).
        # Show only institutions that have recordings in the selected period.
        inst_query = f"""
            SELECT DISTINCT i.id, i.name_uk, i.name_en, i.code
            FROM institutions i
            JOIN location_institutions li ON i.id = li.institution_id
            JOIN locations l ON li.location_id = l.location_id
            JOIN recordings r ON l.location_id = r.location_id
            WHERE {base_inst_condition}
            {institution_condition}
            {date_filter}
            ORDER BY i.name_uk
        """
        inst_result = conn.execute(text(inst_query), params).mappings().fetchall()
        institutions = []
        for row in inst_result:
            display_name = row['name_uk']
            if lang_code == 'en' and row['name_en']:
                display_name = row['name_en']
            
            institutions.append({'id': row['id'], 'text': display_name})

        # 2. Fetch biotopes (depend on dates, access rights, and selected institution).
        biotopes_query = f"""
            SELECT DISTINCT b.id, b.name_ua, b.name_en
            FROM biotopes b
            JOIN location_biotopes lb ON b.id = lb.biotope_id
            JOIN locations l ON lb.location_id = l.location_id
            JOIN recordings r ON l.location_id = r.location_id
            WHERE {selected_condition}
            {date_filter}
            ORDER BY b.name_ua
        """
        biotopes_result = conn.execute(text(biotopes_query), scoped_params).mappings().fetchall()
        biotopes = [{'id': row['id'], 'text': row['name_ua'] if lang_code == 'uk' else row['name_en']} for row in biotopes_result]

        # 3. Fetch locations (depend on dates, access rights, and selected institution).
        locations_query = f"""
            SELECT DISTINCT l.location_id, l.location_name, l.location_name_en
            FROM locations l
            JOIN recordings r ON l.location_id = r.location_id
            WHERE EXISTS (SELECT 1 FROM detections WHERE recording_id = r.recording_id)
            AND {selected_condition}
            {date_filter}
            ORDER BY l.location_name
        """
        locations_result = conn.execute(text(locations_query), scoped_params).mappings().fetchall()
        locations = []
        for row in locations_result:
            display_name = row['location_name']
            if lang_code == 'en' and row['location_name_en']:
                display_name = row['location_name_en']
            locations.append({'id': row['location_id'], 'text': display_name})

        return jsonify({
            'institutions': institutions,
            'ecoregions': _dashboard_ecoregions(conn, lang_code, base_inst_condition, params, date_filter),
            'biotopes': biotopes,
            'locations': locations
        })

    except Exception as e:
        current_app.logger.error(f"Error getting filters data: {e}")
        return jsonify({'error': 'Failed to load filter data'}), 500
    finally:
        if conn:
            conn.close()
            
@pam_bp.route('/<lang_code>/api/pam/get-species-ranking')
def api_get_species_ranking(lang_code):
    """API endpoint to fetch the ranked species table."""
    from .utils import get_species_ranking
    
    try:
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        
        tax_filters = {
            'class': request.args.get('class'),
            'order': request.args.get('order'),
            'family': request.args.get('family'),
            'genus': request.args.get('genus')
        }
        institution_id = _dashboard_institution_filter()
        location_ids_str = request.args.get('locations', '')
        biotope_ids_str = request.args.get('biotopes', '')
        location_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()] or None
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()] or None


        try:
            confidence = float(request.args.get('confidence', 0.75))
        except (ValueError, TypeError):
            confidence = 0.75
        try:
            min_detections = int(request.args.get('min_detections', 5))
        except (ValueError, TypeError):
            min_detections = 5

        mode, model_id = _read_model_mode()

        ranking = get_species_ranking(
            lang_code=lang_code,
            start_date=start_date,
            end_date=end_date,
            confidence=confidence,
            min_detections=min_detections,
            location_ids=location_ids,
            biotope_ids=biotope_ids,
            tax_filters=tax_filters,
            institution_id=institution_id,
            mode=mode, model_id=model_id
        )
        
        return jsonify(ranking)
    
    except Exception as e:
        current_app.logger.error(f"Error in get_species_ranking: {e}")
        current_app.logger.error(traceback.format_exc())
        return jsonify({'error': 'Internal server error'}), 500

@pam_bp.route('/<lang_code>/api/pam/get-overview-stats')
def api_get_overview_stats(lang_code):
    """API endpoint to fetch PAM overview statistics."""
    from .utils import get_overview_statistics
    
    try:
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        institution_id = _dashboard_institution_filter()
        location_ids_str = request.args.get('locations', '')
        biotope_ids_str = request.args.get('biotopes', '')
        location_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()] or None
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()] or None

        tax_filters = {
            'class': request.args.get('class'),
            'order': request.args.get('order'),
            'family': request.args.get('family'),
            'genus': request.args.get('genus')
        }

        try:
            confidence = float(request.args.get('confidence', 0.75))
        except (ValueError, TypeError):
            confidence = 0.75
        
        try:
            min_detections = int(request.args.get('min_detections', 1))
        except (ValueError, TypeError):
            min_detections = 1
            
        mode, model_id = _read_model_mode()

        stats = get_overview_statistics(
            lang_code=lang_code,
            start_date=start_date,
            end_date=end_date,
            confidence=confidence,
            min_detections=min_detections,
            location_ids=location_ids,
            biotope_ids=biotope_ids,
            tax_filters=tax_filters,
            institution_id=institution_id,
            mode=mode, model_id=model_id
        )
        
        return jsonify(stats)
        
    except Exception as e:
        current_app.logger.error(f"Error in get_overview_stats: {e}")
        current_app.logger.error(traceback.format_exc())
        return jsonify({'error': 'Internal server error'}), 500

@pam_bp.route('/<lang_code>/api/pam/get-locations-map')
def api_get_locations_map(lang_code):
    """API endpoint to fetch location map data."""
    from .utils import get_locations_for_map
    
    try:
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        institution_id = _dashboard_institution_filter()
        location_ids_str = request.args.get('locations', '')
        biotope_ids_str = request.args.get('biotopes', '')
        location_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()] or None
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()] or None
        
        tax_filters = {
            'class': request.args.get('class'),
            'order': request.args.get('order'),
            'family': request.args.get('family'),
            'genus': request.args.get('genus')
        }


        try:
            confidence = float(request.args.get('confidence', 0.75))
        except (ValueError, TypeError):
            confidence = 0.75

        try:
            min_detections = int(request.args.get('min_detections', 1))
        except (ValueError, TypeError):
            min_detections = 1
            
        mode, model_id = _read_model_mode()

        locations = get_locations_for_map(
            lang_code=lang_code,
            start_date=start_date,
            end_date=end_date,
            confidence=confidence,
            location_ids=location_ids,
            biotope_ids=biotope_ids,
            min_detections=min_detections,
            tax_filters=tax_filters,
            institution_id=institution_id,
            mode=mode, model_id=model_id
        )
        
        return jsonify(locations)
        
    except Exception as e:
        current_app.logger.error(f"Error in get_locations_map: {e}")
        current_app.logger.error(traceback.format_exc())
        return jsonify({'error': 'Internal server error'}), 500

@pam_bp.route('/<lang_code>/api/verification/segments')
@login_required
@role_required('pam_verifier')
def api_verification_segments(lang_code):
    """API endpoint to fetch paginated and filtered segment list.

    SEC: applies the same access baseline as the verification queue — without it
    this endpoint listed every segment (filename, location name, date) regardless
    of the location's visibility.
    """
    from .utils import get_pam_db_connection
    
    conn = None
    try:
        conn = get_pam_db_connection()
        
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 50, type=int)
        species_id = request.args.get('species_id', type=int)
        status = request.args.get('status', 'all')
        
        # Base query for segments.
        base_query = """
            SELECT seg.id, seg.filename, seg.confidence_level, seg.location_name,
                   seg.recorded_date, seg.recorded_time, seg.status,
                   seg.verification_count, seg.positive_verifications,
                   s.scientific_name, s.common_name_uk, s.common_name_en
            FROM segments seg
            JOIN species s ON seg.species_id = s.species_id
        """
        
        # ACCESS baseline — applied to every query in this endpoint (list, count,
        # per-status counts, average confidence) so the numbers and the rows agree.
        acc_sql, acc_params = _segment_access_sql('seg')

        # Prepare conditions for the main query (access + species and status).
        main_conditions = [acc_sql]
        main_params = dict(acc_params)

        if species_id:
            main_conditions.append("seg.species_id = :species_id")
            main_params['species_id'] = species_id
            
        if status != 'all':
            main_conditions.append("seg.status = :status")
            main_params['status'] = status
        
        main_where_clause = ""
        if main_conditions:
            main_where_clause = "WHERE " + " AND ".join(main_conditions)
        
        # Count query for pagination.
        count_query = text(f"""
            SELECT COUNT(*)
            FROM segments seg
            {main_where_clause}
        """)
        
        total_count = conn.execute(count_query, main_params).scalar()
        
        # Calculate statistics.
        species_only_conditions = [acc_sql]
        species_only_params = dict(acc_params)
        if species_id:
            species_only_conditions.append("seg.species_id = :species_id")
            species_only_params['species_id'] = species_id

        species_only_where = "WHERE " + " AND ".join(species_only_conditions) if species_only_conditions else ""
        
        # Fetch segment counts per status.
        counts_query_sql = text(f"""
            SELECT
                COUNT(CASE WHEN seg.status = 'pending' THEN 1 END) as pending_count,
                COUNT(CASE WHEN seg.status = 'completed' THEN 1 END) as completed_count,
                COUNT(CASE WHEN seg.status = 'archived' THEN 1 END) as archived_count
            FROM segments seg
            {species_only_where}
        """)
        counts_result = conn.execute(counts_query_sql, species_only_params).fetchone()

        # Calculate average confidence.
        avg_confidence_query_sql = text(f"""
            SELECT AVG(seg.confidence_level)
            FROM segments seg
            {main_where_clause}
        """)
        avg_confidence = conn.execute(avg_confidence_query_sql, main_params).scalar() or 0.0
        
        # Main query with pagination.
        offset = (page - 1) * per_page
        pagination_params = main_params.copy()
        pagination_params['limit'] = per_page
        pagination_params['offset'] = offset
        
        main_query = text(f"""
            {base_query}
            {main_where_clause}
            ORDER BY seg.upload_date DESC
            LIMIT :limit OFFSET :offset
        """)
        
        segments = conn.execute(main_query, pagination_params).fetchall()
        
        # Format results.
        segments_data = []
        for seg in segments:
            species_name = seg[9]
            if lang_code == 'uk' and seg[10]:
                species_name = seg[10]
            elif lang_code == 'en' and seg[11]:
                species_name = seg[11]
            
            segments_data.append({
                'id': seg[0],
                'filename': seg[1],
                'confidence_level': round(seg[2], 3) if seg[2] else 0,
                'location_name': seg[3] or '',
                'recorded_date': seg[4].strftime('%d.%m.%Y') if seg[4] else '',
                'recorded_time': seg[5].strftime('%H:%M:%S') if seg[5] else '',
                'status': seg[6] or 'unknown',
                'verification_count': seg[7] or 0,
                'positive_verifications': seg[8] or 0,
                'species_name': species_name
            })
        
        return jsonify({
            'segments': segments_data,
            'pagination': {
                'page': page,
                'per_page': per_page,
                'total': total_count,
                'pages': (total_count + per_page - 1) // per_page if total_count > 0 else 0
            },
            'summary': {
                'pending_count': counts_result.pending_count if counts_result else 0,
                'completed_count': counts_result.completed_count if counts_result else 0,
                'archived_count': counts_result.archived_count if counts_result else 0,
                'avg_confidence': round(float(avg_confidence), 3)
            }
        })
        
    except Exception as e:
        current_app.logger.error(f"Error fetching segments: {e}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        return jsonify({'error': 'Помилка отримання даних'}), 500
    finally:
        if conn:
            conn.close()

def _verification_sample_scope():
    """Return a bounded, parameterized segment filter for sample queue requests."""
    if request.method == 'GET':
        return [], {}
    body = request.get_json(silent=True)
    ids = body.get('segment_ids') if isinstance(body, dict) else None
    # The stratified sampler rounds up each of at most 50 strata, per species.
    if (not isinstance(ids, list)
            or len(ids) > MAX_EXPORT_SPECIES * (MAX_SAMPLE_PER_SPECIES + 49)
            or any(type(value) is not int or not 0 < value < 2**63 for value in ids)):
        raise ValueError('Invalid segment_ids')
    return ["seg.id = ANY(CAST(:sample_ids AS bigint[]))"], {'sample_ids': ids}


def _verification_queue_scope():
    """Combine sample selection with the map's location and time filters."""
    from .recording_scope import RecordingScope

    conditions, params = _verification_sample_scope()
    location_ids = _parse_id_list(request.args.get('location_ids', ''))
    try:
        from_ts = _parse_ts_arg(request.args.get('from_ts'))
        to_ts = _parse_ts_arg(request.args.get('to_ts'))
    except ValueError as exc:
        raise ValueError('Invalid from_ts/to_ts') from exc
    recording_scope = RecordingScope.from_params(request.args)
    det_conditions = []
    if location_ids:
        det_conditions.append("r_det.location_id = ANY(:det_location_ids)")
        params['det_location_ids'] = location_ids
    det_ts = "r_det.datetime_start + (d_det.start_s * interval '1 second')"
    if from_ts:
        det_conditions.append(f"{det_ts} >= CAST(:from_ts AS timestamptz)")
        params['from_ts'] = from_ts
    if to_ts:
        det_conditions.append(f"{det_ts} < CAST(:to_ts AS timestamptz)")
        params['to_ts'] = to_ts
    windows = _parse_windows_arg(request.args.get('windows'))
    if windows:
        # Any of the listed (location, window) pairs; combined with AND with the
        # filters above, so it can only narrow the queue further.
        parts = []
        for i, (loc, w_from, w_to) in enumerate(windows):
            parts.append(f"(r_det.location_id = :w_loc_{i} AND {det_ts} >= CAST(:w_from_{i} AS timestamptz)"
                         f" AND {det_ts} < CAST(:w_to_{i} AS timestamptz))")
            params.update({f'w_loc_{i}': loc, f'w_from_{i}': w_from, f'w_to_{i}': w_to})
        det_conditions.append('(' + ' OR '.join(parts) + ')')
    if recording_scope is not None:
        from .gap_routes import _species_condition
        from .gap_analysis import SCORE_DECIMALS
        from .utils import _confidence_value_sql

        species_id = request.args.get('scope_species_id', type=int)
        if not location_ids or not species_id or not 0 < species_id < 2**31:
            raise ValueError('Recording scope requires a species and locations')
        date_conditions, date_params = recording_scope.where('r_det')
        species_sql, species_params = _species_condition()
        det_conditions.extend(date_conditions)
        det_conditions.extend([
            "d_det.species_id = :scope_species_id",
            "d_det.species_id = seg.species_id",
            f"EXISTS (SELECT 1 FROM species s WHERE s.species_id = d_det.species_id AND ({species_sql}))",
        ])
        params.update(date_params, **species_params, scope_species_id=species_id)
        if 'scope_conf' in request.args:
            confidence = request.args.get('scope_conf', type=float)
            if confidence is None or not 0 <= confidence <= 1:
                raise ValueError('Invalid scope_conf')
            score = _confidence_value_sql(alias='d_det')
            det_conditions.append(
                f"(seg.positive_verifications > 0 OR ROUND(({score})::numeric, {SCORE_DECIMALS}) >= :scope_conf)"
            )
            params['scope_conf'] = confidence
    if det_conditions:
        conditions.append(
            "EXISTS (SELECT 1 FROM detections d_det "
            "JOIN recordings r_det ON r_det.recording_id = d_det.recording_id "
            "WHERE d_det.detection_id = seg.detection_id AND " + " AND ".join(det_conditions) + ")"
        )
    return conditions, params


VERIFICATION_TAXONOMY = (
    ('class_name', 'class', 'classes'),
    ('order_name', 'order_rank', 'orders'),
    ('family_name', 'family', 'families'),
)


def _verification_taxonomy_filters(alias='', exclude=None):
    """Return parameterized predicates for the selected ranks."""
    prefix = f'{alias}.' if alias else ''
    conditions = []
    params = {}
    for key, column, _ in VERIFICATION_TAXONOMY:
        value = request.args.get(key)
        if value and key != exclude:
            conditions.append(f'{prefix}{column} = :{key}')
            params[key] = value
    return conditions, params


def _verification_location_filter():
    """Predicate for the page's location filter (``filter_location_ids``, any of them).

    Goes through the segment's recording, like the institution filter. The map
    links' ``location_ids`` is another thing: it goes through the detection and
    stays fixed for the visit.
    """
    location_ids = _parse_id_list(request.args.get('filter_location_ids', ''))
    if not location_ids:
        return [], {}
    return ["EXISTS (SELECT 1 FROM recordings r_loc "
            "WHERE r_loc.recording_id = seg.recording_id "
            "AND r_loc.location_id = ANY(:filter_location_ids))"], {'filter_location_ids': location_ids}


def _verification_places(conn, lang_code, conditions, params, institution_ids=()):
    """``(institutions, locations)`` with segments matching ``conditions`` (alias ``seg``).

    One query for both lists: with the access baseline of a non-admin each such
    query takes about a second. ``institution_ids`` narrows the locations only.
    """
    rows = conn.execute(text(f"""
        SELECT DISTINCT i.id, i.name_uk, i.name_en,
               l.location_id, l.location_name, l.location_name_en
        FROM segments seg
        JOIN recordings r ON seg.recording_id = r.recording_id
        JOIN locations l ON l.location_id = r.location_id
        LEFT JOIN location_institutions li ON li.location_id = l.location_id
        LEFT JOIN institutions i ON i.id = li.institution_id
        WHERE {' AND '.join(conditions)}
        ORDER BY i.name_uk
    """), params).mappings().fetchall()
    institutions, locations = {}, {}
    for row in rows:
        if row['id'] is not None:
            institutions[row['id']] = (row['name_uk'] if lang_code == 'uk'
                                       else (row['name_en'] or row['name_uk']))
        if not institution_ids or row['id'] in institution_ids:
            locations[row['location_id']] = ((row['location_name_en'] if lang_code == 'en' else None)
                                             or row['location_name'] or str(row['location_id']))
    return ([{'id': key, 'text': name} for key, name in institutions.items()],
            [{'id': key, 'text': name}
             for key, name in sorted(locations.items(), key=lambda item: item[1].casefold())])


@pam_bp.route('/<lang_code>/api/verification/next-segment', methods=['GET', 'POST'])
@login_required
@role_required('pam_verifier')
def api_next_verification_segment(lang_code):
    """API endpoint to fetch the next segment for verification."""
    conn = None
    try:
        g.lang_code = lang_code
        
        try:
            sample_conditions, sample_params = _verification_queue_scope()
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        optimize = request.args.get('sort_by') == 'benefit'
        prepared_id = request.args.get('prepared_segment_id', type=int) if optimize else None
        prefetch_exclude_id = request.args.get('prefetch_exclude_id', type=int) if optimize else None
        skipped_ids = request.args.getlist('skip_segment_id', type=int) if optimize else []
        queue_ids = [*skipped_ids, prepared_id, prefetch_exclude_id]
        if (len(skipped_ids) > pam_priorities.MAX_QUEUE_SKIPS
                or any(sid is not None and not 0 < sid < 2**63 for sid in queue_ids)):
            return jsonify({'error': 'Invalid skip_segment_id'}), 400
        conn = get_pam_db_connection()
        
        species_id = request.args.get('species_id', type=int)
        institution_ids = _parse_id_list(request.args.get('institution_ids', ''))
        # Build the filter dynamically. Base: pending + not-yet-seen-by-this-user
        # (an existing verification row — including an "unknown" vote — hides it).
        conditions = [*pam_priorities.PENDING_FOR_USER, *sample_conditions]
        params = {"user_id": current_user.id, **sample_params}
        if skipped_ids:
            conditions.append("NOT (seg.id = ANY(CAST(:skipped_ids AS bigint[])))")
            params['skipped_ids'] = skipped_ids
        if prefetch_exclude_id is not None:
            conditions.append("seg.id <> :prefetch_exclude_id")
            params['prefetch_exclude_id'] = prefetch_exclude_id
        if prepared_id is not None:
            conditions.append("seg.id = :prepared_id")
            params['prepared_id'] = prepared_id

        tax_conditions, tax_params = _verification_taxonomy_filters('s')
        conditions.extend(tax_conditions)
        params.update(tax_params)

        if species_id:
            conditions.append("seg.species_id = :species_id")
            params["species_id"] = species_id

        # Institution filter: segment → recording → location → institution.
        # Segments without a recording link (unmatched legacy rows) are excluded
        # while a filter is active — acceptable, they can't be attributed.
        if institution_ids:
            conditions.append("""
                EXISTS (
                    SELECT 1 FROM recordings r
                    JOIN location_institutions li ON r.location_id = li.location_id
                    WHERE r.recording_id = seg.recording_id
                      AND li.institution_id = ANY(:institution_ids)
                )
            """)
            params["institution_ids"] = institution_ids

        loc_conditions, loc_params = _verification_location_filter()
        conditions.extend(loc_conditions)
        params.update(loc_params)

        # ACCESS baseline: non-admins only ever get segments from their own
        # institutions, even with no UI filter selected.
        acc_sql, acc_params = _segment_access_sql('seg')
        params.update(acc_params)

        # Priority for segments closest to consensus (more votes first).
        # LEFT JOIN to the locations table (via the recording link) so the
        # location can be shown from the registry, bilingually. seg.location_name
        # (parsed from the filename) stays as the fallback when there is no link.
        # Rights holder for the copyright line under the spectrogram: the
        # recording belongs to the institution that runs the recorder, and a
        # location may be shared by several. Resolved in SQL (a correlated
        # aggregate) rather than a second round trip, since it is one row.
        params['rights_lang'] = g.lang_code
        preferred_segment = request.args.get('preferred_segment_id', type=int)
        has_preferred = preferred_segment is not None and 0 < preferred_segment < 2**63
        if has_preferred:
            params['preferred_segment'] = preferred_segment
        if optimize or has_preferred:
            params['is_admin'] = pam_access.is_admin(current_user)
            params['roles'] = pam_access.role_names(current_user)

        ranking = ''
        if optimize and prepared_id is None:
            params['confidence'] = pam_priorities.PRIORITY_CONFIDENCE
            ranking = pam_priorities.ranking_ctes(
                acc_sql, conditions, filter_territories=bool(institution_ids),
            )
            preferred_order = 'segment_id <> :preferred_segment, ' if has_preferred else ''
            selection = f"""
                JOIN (
                    SELECT segment_id FROM candidates
                    ORDER BY {preferred_order}{pam_priorities.PRIORITY_ORDER} LIMIT 1
                ) chosen ON chosen.segment_id = seg.id
            """
        else:
            conditions.append(acc_sql)
            preferred_order = ''
            if optimize or has_preferred:
                conditions.append("(:is_admin OR s.required_role IS NULL OR s.required_role = ANY(:roles))")
            if has_preferred:
                preferred_order = 'CASE WHEN seg.id = :preferred_segment THEN 0 ELSE 1 END, '
            selection = f"""
                WHERE {' AND '.join(conditions)}
                ORDER BY {preferred_order}COALESCE(seg.verification_count, 0) DESC, RANDOM() LIMIT 1
            """
        query = text(f"""
            {ranking}
            SELECT seg.id, seg.filename, seg.confidence_level, seg.location_name,
                   seg.recorded_date, seg.recorded_time, seg.file_path,
                   s.scientific_name, s.common_name_uk, s.common_name_en,
                   l.location_name AS loc_name_uk, l.location_name_en AS loc_name_en,
                   (SELECT string_agg(
                               CASE WHEN :rights_lang = 'en'
                                    THEN COALESCE(i_own.name_en, i_own.name_uk)
                                    ELSE i_own.name_uk END,
                               ', ' ORDER BY i_own.name_uk)
                      FROM location_institutions li_own
                      JOIN institutions i_own ON i_own.id = li_own.institution_id
                     WHERE li_own.location_id = r.location_id) AS rights_holder,
                   seg.window_start_s
            FROM segments seg
            JOIN species s ON seg.species_id = s.species_id
            LEFT JOIN recordings r ON seg.recording_id = r.recording_id
            LEFT JOIN locations l ON r.location_id = l.location_id
            {selection}
        """)

        result = conn.execute(query, params).fetchone()
        
        if not result:
            return jsonify({
                'message': 'Немає сегментів для верифікації за вибраними критеріями'
            }), 404
        
        scientific_name = result[7]
        common_name_uk = result[8]
        common_name_en = result[9]
        
        display_name = scientific_name
        if g.lang_code == 'uk' and common_name_uk:
            display_name = f"{common_name_uk} ({scientific_name})"
        elif g.lang_code == 'en' and common_name_en:
            display_name = f"{common_name_en} ({scientific_name})"

        # Location: prefer the registry record (bilingual) over the filename-parsed
        # seg.location_name. UK → location_name; EN → location_name_en (→ UK → filename).
        loc_name_uk = result[10]
        loc_name_en = result[11]
        seg_location = result[3]  # parsed from filename — fallback
        if g.lang_code == 'en':
            location_name = loc_name_en or loc_name_uk or seg_location
        else:
            location_name = loc_name_uk or seg_location

        audio_url = url_for('pam.serve_verification_audio',
                           lang_code=g.lang_code,
                           segment_id=result[0],
                           _external=True)

        return jsonify({
            'segment_id': result[0],
            'filename': result[1],
            'confidence_level': round(result[2], 3) if result[2] is not None else None,
            'location_name': location_name,
            'recorded_date': result[4].strftime('%d.%m.%Y'),
            'recorded_time': result[5].strftime('%H:%M:%S'),
            'species_display_name': display_name,
            # Owner of the audio. None when the location carries no institution
            # (or the segment has no recording link) — the page then shows a
            # generic notice instead of an empty line.
            'rights_holder': result[12],
            # Sent separately from the display name so the page can build an
            # external reference link (xeno-canto) without re-parsing the
            # "Common name (Scientific name)" string.
            'scientific_name': scientific_name,
            'audio_url': audio_url,
            # Second of the clip where the 3 s to be judged begin (NULL = the clip starts with them).
            'window_start_s': result[13] or 0,
            # Upper limit of the page's frequency sliders (Nyquist = rate / 2).
            # Header read only; None when the file cannot be read.
            'sample_rate': sample_rate_of(result[6]) if result[6] else None,
            # The verifier's own comment, e.g. left before a "skip" (2026-12-17).
            'my_comment': segment_comments.get_comment(conn, result[0], current_user.id),
        })
        
    except Exception as e:
        current_app.logger.error(f"Error getting next verification segment: {e}")
        # Log the full traceback for better diagnostics.
        current_app.logger.error(traceback.format_exc())
        return jsonify({'error': 'Помилка отримання сегменту'}), 500
    finally:
        if conn:
            conn.close()
            
@pam_bp.route('/<lang_code>/api/verification/submit', methods=['POST'])
@login_required  
@role_required('pam_verifier')
def api_submit_verification(lang_code):
    """API endpoint to save verification results."""
    conn = None
    try:
        data = request.json
        if not data:
            return jsonify({'success': False, 'error': 'Немає даних для обробки'}), 400
            
        segment_id = data.get('segment_id')
        verification_result = data.get('verification_result')  # 1=yes, 0=no, 2=unknown, None=skip
        correction_token = data.get('correction_token')
        # Verifier comment (2026-12-17): saved with the answer when the page sends it.
        has_comment = 'comment' in data
        try:
            comment = segment_comments.clean_comment(data.get('comment'))
        except ValueError as e:
            return jsonify({'success': False, 'error': str(e)}), 400

        current_app.logger.info(f"Received verification: segment_id={segment_id}, result={verification_result}")

        if not segment_id:
            return jsonify({'success': False, 'error': 'ID сегменту обов\'язковий'}), 400

        if verification_result not in [0, 1, 2, None]:
            return jsonify({
                'success': False,
                'error': 'Результат верифікації має бути 0, 1, 2 або null'
            }), 400
        
        signer = URLSafeTimedSerializer(current_app.secret_key, salt='pam-verification-correction')
        correction_scope = [current_user.id, segment_id]
        correcting = correction_token is not None
        if correcting:
            try:
                valid_correction = (
                    isinstance(correction_token, str)
                    and signer.loads(correction_token, max_age=15 * 60) == correction_scope
                )
            except BadData:
                valid_correction = False
            if not valid_correction:
                return jsonify({'success': False, 'error': _('Не вдалося відкрити відповідь для виправлення.')}), 409

        conn = get_pam_db_connection()

        # Serialize votes and status changes for the same segment.
        segment_check = conn.execute(
            text("SELECT id, status FROM segments WHERE id = :segment_id FOR UPDATE"),
            {"segment_id": segment_id}
        ).fetchone()
        
        if not segment_check:
            return jsonify({'success': False, 'error': 'Сегмент не знайдено'}), 404
            
        status = segment_check[1]
        if status != 'pending' and not (correcting and status in ('completed', 'discarded')):
            return jsonify({
                'success': False,
                'error': 'Сегмент вже не потребує верифікації'
            }), 400

        # ACCESS: non-admins may only verify segments in their institutions.
        acc_sql, acc_params = _segment_access_sql('seg')
        if acc_sql != 'TRUE':
            allowed = conn.execute(
                text(f"SELECT 1 FROM segments seg WHERE seg.id = :sid AND {acc_sql}"),
                {"sid": segment_id, **acc_params}
            ).fetchone()
            if not allowed:
                return jsonify({'success': False, 'error': 'Немає доступу до цього сегмента'}), 403
        
        # Check whether the user has already verified this segment.
        existing = conn.execute(text("""
            SELECT id FROM segment_verifications 
            WHERE segment_id = :segment_id AND user_id = :user_id
        """), {
            "segment_id": segment_id, 
            "user_id": current_user.id
        }).fetchone()
        
        if correcting and not existing:
            return jsonify({'success': False, 'error': _('Не вдалося відкрити відповідь для виправлення.')}), 409

        if correcting and status == 'discarded':
            # The vote trigger preserves discarded status. Reopen it so the
            # trigger and the unknown-vote rule can evaluate the corrected votes.
            conn.execute(text("UPDATE segments SET status = 'pending' WHERE id = :segment_id"),
                         {"segment_id": segment_id})

        if existing:
            # Update existing verification.
            conn.execute(text("""
                UPDATE segment_verifications 
                SET verification_result = :verification_result, verified_at = CURRENT_TIMESTAMP
                WHERE segment_id = :segment_id AND user_id = :user_id
            """), {
                "verification_result": verification_result,
                "segment_id": segment_id, 
                "user_id": current_user.id
            })
            action = 'updated'
        else:
            # Create new verification.
            conn.execute(text("""
                INSERT INTO segment_verifications (segment_id, user_id, verification_result)
                VALUES (:segment_id, :user_id, :verification_result)
            """), {
                "segment_id": segment_id,
                "user_id": current_user.id,
                "verification_result": verification_result
            })
            action = 'created'

        # "Unknown" handling: once UNKNOWN_DISCARD_THRESHOLD users say "don't
        # know" AND there is no meaningful (yes/no) vote, the segment carries no
        # usable signal — mark it 'discarded' so it stops being served to anyone
        # (next-segment filters status='pending'). The unknown row itself already
        # hides it from THIS user. The trigger ignores unknown votes for
        # consensus, so this is the only place discard can happen.
        UNKNOWN_DISCARD_THRESHOLD = 3
        discarded = False
        if verification_result == 2 or correcting:
            counts = conn.execute(text("""
                SELECT COUNT(*) FILTER (WHERE verification_result = 2)        AS unknown_votes,
                       COUNT(*) FILTER (WHERE verification_result IN (0, 1))  AS meaningful_votes
                FROM segment_verifications
                WHERE segment_id = :segment_id
            """), {"segment_id": segment_id}).fetchone()
            if counts.unknown_votes >= UNKNOWN_DISCARD_THRESHOLD and counts.meaningful_votes == 0:
                conn.execute(
                    text("UPDATE segments SET status = 'discarded' WHERE id = :segment_id"),
                    {"segment_id": segment_id}
                )
                discarded = True
                current_app.logger.info(
                    f"Segment {segment_id} discarded: {counts.unknown_votes} unknown votes, no yes/no")

        if has_comment:
            segment_comments.save_comment(conn, segment_id, current_user.id, comment)

        priority_changed = correcting
        if not correcting and data.get('check_priority') is True and verification_result in (0, 1):
            priority_changed = conn.execute(text("""
                SELECT status = 'completed' FROM segments WHERE id = :segment_id
            """), {"segment_id": segment_id}).scalar()
        next_correction_token = signer.dumps(correction_scope)
        conn.commit()

        # Weighted closing rule: rebuild people's records once a day (cheap check).
        try:
            from .verifier_weights import maybe_refresh_async
            maybe_refresh_async(get_pam_engine())
        except Exception as exc:  # never let it break a vote
            current_app.logger.warning(f'pam verifier weights refresh check failed: {exc}')

        current_app.logger.info(
            f"Verification {action} by user {current_user.username} for segment {segment_id}: {verification_result}"
        )

        return jsonify({
            'success': True,
            'message': 'Верифікацію збережено успішно',
            'action': action,
            'discarded': discarded,
            'priority_changed': priority_changed,
            'correction_token': next_correction_token
        })
        
    except Exception as e:
        if conn:
            conn.rollback()
        current_app.logger.error(f"Error submitting verification: {e}")
        current_app.logger.error(f"Request data: {request.get_data()}")
        return jsonify({'success': False, 'error': 'Помилка збереження верифікації'}), 500
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/api/verification/stats', methods=['GET', 'POST'])
@login_required
@role_required('pam_verifier')
def api_verification_stats(lang_code):
    """API endpoint to fetch the current user's verification statistics (filterable by species_id)."""
    conn = None
    try:
        try:
            sample_conditions, sample_params = _verification_queue_scope()
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        conn = get_pam_db_connection()
        species_id = request.args.get('species_id', type=int)
        institution_ids = _parse_id_list(request.args.get('institution_ids', ''))

        # --- Prepare query conditions and parameters ---
        params = {'user_id': current_user.id, **sample_params}

        # Conditions for user verification statistics (verified segments).
        user_stats_conditions = ["sv.user_id = :user_id"] + sample_conditions
        # Conditions for counting remaining (unverified) segments.
        remaining_conditions = ["seg.status = 'pending'"] + sample_conditions

        tax_conditions, tax_params = _verification_taxonomy_filters()
        if tax_conditions:
            params.update(tax_params)
            tax_scope = ("seg.species_id IN (SELECT species_id FROM species WHERE "
                         + " AND ".join(tax_conditions) + ")")
            user_stats_conditions.append(tax_scope)
            remaining_conditions.append(tax_scope)

        if species_id:
            params['species_id'] = species_id
            user_stats_conditions.append("seg.species_id = :species_id")
            remaining_conditions.append("seg.species_id = :species_id")

        # Institution filter narrows every card, like the taxonomy and species
        # filters do. (Until 2026-11-25 it narrowed only "remaining", so with an
        # institution selected Total/Positive/Negative still showed the user's
        # whole history while the other filters narrowed them.)
        if institution_ids:
            params['institution_ids'] = institution_ids
            institution_scope = """
                EXISTS (
                    SELECT 1 FROM recordings r
                    JOIN location_institutions li ON r.location_id = li.location_id
                    WHERE r.recording_id = seg.recording_id
                      AND li.institution_id = ANY(:institution_ids)
                )
            """
            user_stats_conditions.append(institution_scope)
            remaining_conditions.append(institution_scope)

        loc_conditions, loc_params = _verification_location_filter()
        user_stats_conditions.extend(loc_conditions)
        remaining_conditions.extend(loc_conditions)
        params.update(loc_params)

        # ACCESS baseline for the "remaining" count (non-admins: own institutions).
        acc_sql, acc_params = _segment_access_sql('seg')
        remaining_conditions.append(acc_sql)
        if sample_conditions:
            user_stats_conditions.append(acc_sql)
        params.update(acc_params)

        user_stats_where = " AND ".join(user_stats_conditions)
        remaining_where = " AND ".join(remaining_conditions)
        
        # --- Query 1: Verified segment statistics ---
        user_stats_query = text(f"""
            SELECT 
                COUNT(*) as total_verifications,
                COUNT(CASE WHEN sv.verification_result = 1 THEN 1 END) as positive_verifications,
                COUNT(CASE WHEN sv.verification_result = 0 THEN 1 END) as negative_verifications,
                COUNT(CASE WHEN sv.verification_result IS NULL THEN 1 END) as skipped_verifications
            FROM segment_verifications sv
            JOIN segments seg ON sv.segment_id = seg.id
            WHERE {user_stats_where}
        """)
        user_stats = conn.execute(user_stats_query, params).fetchone()
        
        # --- Query 2: Count remaining segments for verification ---
        remaining_query = text(f"""
            SELECT COUNT(DISTINCT seg.id)
            FROM segments seg
            WHERE {remaining_where}
              AND seg.id NOT IN (
                SELECT sv.segment_id 
                FROM segment_verifications sv 
                WHERE sv.user_id = :user_id
            )
        """)
        remaining_count = conn.execute(remaining_query, params).scalar()

        # --- Query 3: Per-species statistics ---
        species_stats_query = text(f"""
            SELECT s.scientific_name, s.common_name_uk, s.common_name_en,
                   COUNT(*) as verifications_count,
                   COUNT(CASE WHEN sv.verification_result = 1 THEN 1 END) as positive_count
            FROM segment_verifications sv
            JOIN segments seg ON sv.segment_id = seg.id
            JOIN species s ON seg.species_id = s.species_id
            WHERE {user_stats_where}
            GROUP BY s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en
            ORDER BY verifications_count DESC
        """)
        species_stats_results = conn.execute(species_stats_query, params).fetchall()
        
        species_data = []
        for row in species_stats_results:
            species_name = row[0]
            if g.lang_code == 'uk' and row[1]:
                species_name = row[1]
            elif g.lang_code == 'en' and row[2]:
                species_name = row[2]
                
            species_data.append({
                'species_name': species_name,
                'total_verifications': row[3],
                'positive_verifications': row[4],
                'accuracy_rate': round(row[4] / row[3] * 100, 1) if row[3] > 0 else 0
            })
        
        return jsonify({
            'user_stats': {
                'total_verifications': user_stats.total_verifications if user_stats else 0,
                'positive_verifications': user_stats.positive_verifications if user_stats else 0,
                'negative_verifications': user_stats.negative_verifications if user_stats else 0,
                'skipped_verifications': user_stats.skipped_verifications if user_stats else 0,
                'remaining_verifications': remaining_count if remaining_count is not None else 0
            },
            'species_stats': species_data
        })
        
    except Exception as e:
        current_app.logger.error(f"Error getting verification stats: {e}")
        return jsonify({'error': 'Помилка отримання статистики'}), 500
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/api/verification/filter-options', methods=['GET', 'POST'])
@login_required
@role_required('pam_verifier')
def api_verification_filter_options(lang_code):
    """Return each filter's options under all other selections and the pending scope."""
    conn = None
    try:
        try:
            sample_conditions, sample_params = _verification_queue_scope()
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        conn = get_pam_db_connection()
        g.lang_code = lang_code
        species_id = request.args.get('species_id', type=int)
        institution_ids = _parse_id_list(request.args.get('institution_ids', ''))

        acc_sql, acc_params = _segment_access_sql('seg')

        pending_conditions = ["seg.status = 'pending'", *sample_conditions]
        option_conditions = [*pending_conditions, acc_sql]
        option_params = {**sample_params, **acc_params}
        inst_join = ""
        if institution_ids:
            inst_join = ("JOIN recordings r ON seg.recording_id = r.recording_id "
                         "JOIN location_institutions li ON r.location_id = li.location_id")
            option_conditions.append("li.institution_id = ANY(:inst_ids)")
            option_params['inst_ids'] = institution_ids
        loc_conditions, loc_params = _verification_location_filter()
        option_conditions.extend(loc_conditions)
        option_params.update(loc_params)

        options = {}
        for key, column, options_key in VERIFICATION_TAXONOMY:
            tax_conditions, tax_params = _verification_taxonomy_filters('s', exclude=key)
            conditions = [*option_conditions, *tax_conditions, f"s.{column} <> ''"]
            params = {**option_params, **tax_params}
            if species_id:
                conditions.append("seg.species_id = :species_id")
                params['species_id'] = species_id
            names = conn.execute(text(f"""
                SELECT DISTINCT s.{column}
                FROM segments seg
                JOIN species s ON seg.species_id = s.species_id
                {inst_join}
                WHERE {' AND '.join(conditions)}
                ORDER BY s.{column}
            """), params).scalars()
            options[options_key] = [{'id': name, 'text': name} for name in names]

        tax_conditions, tax_params = _verification_taxonomy_filters('s')
        species_rows = conn.execute(text(f"""
            SELECT DISTINCT s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en
            FROM segments seg
            JOIN species s ON seg.species_id = s.species_id
            {inst_join}
            WHERE {' AND '.join(option_conditions + tax_conditions)}
            ORDER BY s.scientific_name
        """), {**option_params, **tax_params}).mappings().fetchall()
        species = []
        for row in species_rows:
            display = row['scientific_name']
            if lang_code == 'uk' and row['common_name_uk']:
                display = f"{row['common_name_uk']} ({row['scientific_name']})"
            elif lang_code == 'en' and row['common_name_en']:
                display = f"{row['common_name_en']} ({row['scientific_name']})"
            species.append({'id': row['species_id'], 'text': display})

        # --- institutions and locations with pending segments for the selected taxa/species ---
        # Institutions ignore institution_ids itself and the locations: these are
        # picked inside an institution, so they must not hide the other institutions.
        # Locations are narrowed by the institution and ignore their own selection.
        inst_params = sample_params.copy()
        inst_cond = pending_conditions.copy()
        if species_id:
            inst_cond.append("seg.species_id = :species_id")
            inst_params['species_id'] = species_id
        tax_conditions, tax_params = _verification_taxonomy_filters()
        if tax_conditions:
            inst_cond.append("seg.species_id IN (SELECT species_id FROM species WHERE "
                             + " AND ".join(tax_conditions) + ")")
            inst_params.update(tax_params)
        # Same access rule as the queue: public locations plus own institutions.
        inst_cond.append(acc_sql)
        inst_params.update(acc_params)
        institutions, locations = _verification_places(
            conn, lang_code, inst_cond, inst_params, institution_ids)

        return jsonify({**options, 'species': species, 'institutions': institutions,
                        'locations': locations})
    except Exception as e:
        current_app.logger.error(f"api_verification_filter_options error: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load filter options'}), 500
    finally:
        if conn:
            conn.close()


def _confine_to_pam_base(path):
    """#26 (SEC-013): only allow paths inside PAM_UPLOAD_PATH.

    Returns realpath if it is within the base; otherwise abort(403). Guards against
    a tampered file_path in the DB (insider / future SQLi / compromised admin)
    that would otherwise serve arbitrary server files. If PAM_UPLOAD_PATH is not
    configured, logs an error and passes through to avoid regressing existing behaviour.
    """
    base = current_app.config.get('PAM_UPLOAD_PATH')
    if not base:
        current_app.logger.error(
            "PAM_UPLOAD_PATH not configured — path confinement skipped (#26).")
        return path
    allowed_base = os.path.realpath(base)
    target = os.path.realpath(path)
    if target != allowed_base and not target.startswith(allowed_base + os.sep):
        current_app.logger.warning(
            f"PAM path confinement (#26): '{path}' outside the allowed base — 403.")
        abort(403)
    return target


def segment_file_for_current_user(conn, segment_id):
    """file_path of a segment the current user may listen to, or None.

    The rule of the verification queue (2026-12-17): the module's location
    access (``_segment_access_sql``) and the species' ``required_role``. The role
    is checked with ``has_role``, which follows the role hierarchy (a manager
    holds pam_verifier), not by comparing raw role names in SQL. None covers
    both "no such segment" and "not yours", so a 404 leaks nothing.
    """
    acc_sql, params = _segment_access_sql('seg')
    row = conn.execute(text(f"""
        SELECT seg.file_path, s.required_role
        FROM segments seg
        LEFT JOIN species s ON s.species_id = seg.species_id
        WHERE seg.id = :segment_id AND {acc_sql}
    """), {**params, 'segment_id': segment_id}).fetchone()
    if not row or not row[0]:
        return None
    required = row[1]
    if required and not (pam_access.is_admin(current_user) or current_user.has_role(required)):
        return None
    return row[0]


@pam_bp.route('/<lang_code>/audio/segments/<int:segment_id>')
@login_required
@role_required('pam_verifier')
def serve_verification_audio(lang_code, segment_id):
    """Serve audio files for segment verification."""
    conn = None
    try:
        conn = get_pam_db_connection()

        # Only segments the user could get in the verification queue.
        file_path = segment_file_for_current_user(conn, segment_id)
        if not file_path:
            current_app.logger.info(f"Audio request: segment {segment_id} missing or not accessible")
            abort(404)

        # #26 (SEC-013): confirm the path is inside PAM_UPLOAD_PATH;
        # a tampered DB file_path could otherwise serve arbitrary server files.
        _confine_to_pam_base(file_path)

        current_app.logger.info(f"Serving audio file: {file_path}")
        
        if not os.path.exists(file_path):
            current_app.logger.error(f"Audio file not found: {file_path}")
            abort(404)
        
        directory = os.path.dirname(file_path)
        file_name = os.path.basename(file_path)
        
        return send_from_directory(directory, file_name, as_attachment=False)

    except HTTPException:
        raise   # 403 / 404 above stay what they are (they used to become 500)
    except Exception as e:
        current_app.logger.error(f"Error serving audio file for segment {segment_id}: {e}")
        abort(500)
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/api/evaluation/detailed-results')
def api_detailed_evaluation_results(lang_code):
    """API endpoint to fetch detailed evaluation results with pagination."""
    from .utils import get_pam_db_connection
    
    conn = None
    try:
        # Fetch request parameters.
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 20, type=int)
        sort_by = request.args.get('sort_by', 'precision_score')
        order = request.args.get('order', 'desc')
        
        # Validate sort parameters.
        sort_field_mapping = {
            'precision_score': 'e.precision_score',
            'total_samples': 'e.total_samples',
            'logistic_r_squared': 'e.logistic_r_squared',
            'p0_9_threshold': 'e.p0_9_threshold',
            'p0_95_threshold': 'e.p0_95_threshold',
            'p0_99_threshold': 'e.p0_99_threshold'
        }
        
        if sort_by not in sort_field_mapping:
            sort_by = 'precision_score'
        if order not in ['asc', 'desc']:
            order = 'desc'
        
        sort_field = sort_field_mapping[sort_by]

        conn = get_pam_db_connection()

        # Scope to the selected model (default: reference). is_current is now
        # per (species, model), so the filter is required to avoid mixing models.
        selected_model_id, _is_ref = _resolve_model_choice(
            request.args.get('model_id', type=int))

        offset = (page - 1) * per_page

        # Explicit column list including new threshold confidence intervals.
        # Column index reference:
        # 0-3:   species info
        # 4-7:   main statistics
        # 8-10:  threshold values
        # 11-12: precision CI
        # 13-18: threshold CIs
        query = f"""
            SELECT e.species_id, s.scientific_name, s.common_name_uk, s.common_name_en,
                e.precision_score, e.total_samples, e.calculated_at,
                e.logistic_r_squared,
                e.p0_9_threshold, e.p0_95_threshold, e.p0_99_threshold,
                e.precision_lower_ci, e.precision_upper_ci,
                e.p0_9_lower_ci, e.p0_9_upper_ci,
                e.p0_95_lower_ci, e.p0_95_upper_ci,
                e.p0_99_lower_ci, e.p0_99_upper_ci
            FROM evaluation e
            JOIN species s ON e.species_id = s.species_id
            WHERE e.is_current = TRUE AND e.model_id = :model_id
            ORDER BY {sort_field} {order.upper()} NULLS LAST
            LIMIT :per_page OFFSET :offset
        """

        results = conn.execute(text(query), {
            'per_page': per_page,
            'offset': offset,
            'model_id': selected_model_id
        }).fetchall()

        # Fetch total row count.
        total_count = conn.execute(text("""
            SELECT COUNT(*) FROM evaluation WHERE is_current = TRUE AND model_id = :model_id
        """), {'model_id': selected_model_id}).fetchone()[0]
        
        # Build result list.
        detailed_results = []
        for i, row in enumerate(results):
            
            species_name = row[1]  # scientific_name
            if lang_code == 'uk' and row[2]:  # common_name_uk
                species_name = row[2]
            elif lang_code == 'en' and row[3]:  # common_name_en
                species_name = row[3]
                
            detailed_results.append({
                'species_id': row[0],
                'species_name': species_name,
                'scientific_name': row[1],
                
                # Core metrics.
                'precision': round(row[4], 3) if row[4] is not None else 0,
                'precision_lower': round(row[11], 3) if row[11] is not None else None,
                'precision_upper': round(row[12], 3) if row[12] is not None else None,
                
                'total_samples': row[5] if row[5] is not None else 0,
                'calculated_at': row[6].strftime('%d.%m.%Y %H:%M') if row[6] else None,
                'logistic_r_squared': round(row[7], 3) if row[7] is not None else None,
                
                # 90% threshold.
                'p0_9_threshold': round(row[8], 3) if row[8] is not None else None,
                'p0_9_lower': round(row[13], 3) if row[13] is not None else None,
                'p0_9_upper': round(row[14], 3) if row[14] is not None else None,
                
                # 95% threshold.
                'p0_95_threshold': round(row[9], 3) if row[9] is not None else None,
                'p0_95_lower': round(row[15], 3) if row[15] is not None else None,
                'p0_95_upper': round(row[16], 3) if row[16] is not None else None,
                
                # 99% threshold.
                'p0_99_threshold': round(row[10], 3) if row[10] is not None else None,
                'p0_99_lower': round(row[17], 3) if row[17] is not None else None,
                'p0_99_upper': round(row[18], 3) if row[18] is not None else None
            })
        
        response_data = {
            'results': detailed_results,
            'pagination': {
                'page': page,
                'per_page': per_page,
                'total': total_count,
                'pages': (total_count + per_page - 1) // per_page
            },
            'sort_by': sort_by,
            'order': order
        }
        
        return jsonify(response_data)
        
    except Exception as e:
        current_app.logger.error("=== API DETAILED EVALUATION RESULTS ERROR ===")
        current_app.logger.error(f"Error message: {str(e)}")
        current_app.logger.error(f"Full traceback: {traceback.format_exc()}")
        return jsonify({'error': 'Помилка отримання детальних результатів'}), 500
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/admin/evaluation/recalculate', methods=['POST'])
@login_required
@role_required('admin')
def admin_recalculate_metrics(lang_code):
    """Admin route to recalculate all evaluation metrics."""
    from .pam_evaluation_utils import recalculate_all_metrics
    
    try:
        min_verifications = request.form.get('min_verifications', 2, type=int)

        species_choice = request.form.get('species_choice')
        target_species_id = None

        if species_choice and species_choice != 'all':
            try:
                target_species_id = int(species_choice)
            except ValueError:
                pass  # Garbage input falls back to None (i.e., 'all').
        
        if min_verifications < 1 or min_verifications > 10:
            flash('Мінімальна кількість верифікацій має бути між 1 та 10.', 'warning')
            return redirect(url_for('pam.pam_admin', lang_code=lang_code))
        
        current_app.logger.info(f"Metrics recalculation started by admin {current_user.username}")
        
        result = recalculate_all_metrics(current_user.id, min_verifications, target_species_id=target_species_id)

        if result['success']:
            calc_count = result['calculated_count']
            fail_count = result['failed_count']
            mode = result.get('mode')

            # 1. Top-level summary.
            if calc_count == 0:
                # Nothing calculated — not an error, but not success either.
                if mode == 'single':
                    flash('Для цього виду метрики не пораховано (недостатньо даних).', 'warning')
                else:
                    flash('Жоден вид не пройшов перерахунок — недостатньо даних.', 'warning')
            elif mode == 'single':
                flash('Перерахунок завершено для 1 виду.', 'success')
            else:
                flash(
                    f'Метрики перераховано: {calc_count} вид(ів), '
                    f'пропущено: {fail_count}.',
                    'success' if fail_count == 0 else 'info'
                )

            # 2. Skipped-species details — specific reasons.
            for detail in result.get('failed_species_detail', [])[:5]:
                flash(detail['message'], 'info')
            extra = len(result.get('failed_species_detail', [])) - 5
            if extra > 0:
                flash(f'... та ще {extra} вид(ів) з недостатніми даними.', 'info')

        else:
            # Structured error — severity level depends on reason.
            reason = result.get('reason')
            msg = result.get('error', 'Невідома помилка')
            if reason in ('insufficient_data', 'no_eligible_species'):
                flash(msg, 'warning')
            else:
                flash(f'Помилка перерахунку метрик: {msg}', 'danger')

    except Exception as e:
        current_app.logger.error(f"Error in admin recalculate metrics: {e}")
        flash('Неочікувана помилка під час перерахунку метрик.', 'danger')
    
    return redirect(url_for('pam.pam_admin', lang_code=lang_code))

@pam_bp.route('/<lang_code>/admin/verification/cleanup', methods=['POST'])
@login_required
@role_required('admin')
def admin_cleanup_verifications(lang_code):
    """Admin route to delete files for completed verifications."""
    from .pam_evaluation_utils import cleanup_completed_verifications
    
    try:
        current_app.logger.info(f"Verification cleanup started by admin {current_user.username}")
        
        result = cleanup_completed_verifications()
        
        if result['success']:
            flash(
                f'Очищення завершено! '
                f'Видалено файлів: {result["deleted_files"]}, '
                f'звільнено місця: {result["deleted_size_mb"]} MB',
                'success'
            )
            
            if result['errors']:
                error_msg = f'Помилки: {len(result["errors"])}'
                flash(error_msg, 'warning')
        else:
            flash(f'Помилка очищення: {result.get("error", "Невідома помилка")}', 'danger')
        
    except Exception as e:
        current_app.logger.error(f"Error in admin cleanup: {e}")
        flash('Неспідівана помилка під час очищення файлів.', 'danger')
    
    return redirect(url_for('pam.pam_admin', lang_code=lang_code))

@pam_bp.route('/<lang_code>/api/verification/consensus-status')
@login_required
@role_required('manager')
def api_consensus_status(lang_code):
    """API endpoint to fetch verification consensus statistics."""
    from .utils import get_pam_db_connection
    
    conn = None
    try:
        conn = get_pam_db_connection()
        
        status_stats = conn.execute("""
            SELECT status, COUNT(*) 
            FROM segments 
            GROUP BY status
        """).fetchall()
        
        consensus_stats = conn.execute("""
            SELECT 
                COUNT(CASE WHEN verification_count >= 2 AND status IN ('completed', 'archived') THEN 1 END) as reached_consensus,
                COUNT(CASE WHEN verification_count = 1 THEN 1 END) as need_more_verifications,
                COUNT(CASE WHEN verification_count = 0 THEN 1 END) as no_verifications
            FROM segments
        """).fetchone()
        
        top_verifiers = conn.execute("""
            SELECT 
                sv.user_id,
                COUNT(*) as total_verifications,
                COUNT(CASE WHEN sv.verification_result = 1 THEN 1 END) as positive_verifications,
                ROUND(COUNT(CASE WHEN sv.verification_result = 1 THEN 1 END) * 100.0 / COUNT(*), 1) as positive_rate
            FROM segment_verifications sv
            GROUP BY sv.user_id
            ORDER BY COUNT(*) DESC
            LIMIT 5
        """).fetchall()
        
        if top_verifiers:
            user_ids = [v[0] for v in top_verifiers]
            from app.models import User
            users = User.query.filter(User.id.in_(user_ids)).all()
            user_map = {u.id: u.username for u in users}
            
            top_verifiers_with_names = []
            for user_id, total, positive, rate in top_verifiers:
                top_verifiers_with_names.append({
                    'user_id': user_id,
                    'username': user_map.get(user_id, f'User {user_id}'),
                    'total_verifications': total,
                    'positive_verifications': positive,
                    'positive_rate': rate
                })
        else:
            top_verifiers_with_names = []
        
        return jsonify({
            'status_stats': dict(status_stats),
            'consensus_stats': {
                'reached_consensus': consensus_stats[0],
                'need_more_verifications': consensus_stats[1],
                'no_verifications': consensus_stats[2]
            },
            'top_verifiers': top_verifiers_with_names
        })
        
    except Exception as e:
        current_app.logger.error(f"Error getting consensus status: {e}")
        return jsonify({'error': 'Помилка отримання статистики консенсусу'}), 500
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/audio/spectrograms/<int:segment_id>')
@login_required
@role_required('pam_verifier')
def serve_spectrogram_image(lang_code, segment_id):
    """Serve spectrogram images for segments."""
    conn = None
    try:
        conn = get_pam_db_connection()

        # Only segments the user could get in the verification queue.
        audio_path = segment_file_for_current_user(conn, segment_id)
        if not audio_path:
            current_app.logger.info(f"Spectrogram request: segment {segment_id} missing or not accessible")
            abort(404)

        # #26 (SEC-013): confirm the path is inside PAM_UPLOAD_PATH
        # (guards both spectrogram generation and serving the image from that directory).
        _confine_to_pam_base(audio_path)

        base_path, _ = os.path.splitext(audio_path)
        spectrogram_path = f"{base_path}.png"

        # If the image is missing, generate it on the fly.
        if not os.path.exists(spectrogram_path):
            current_app.logger.info(f"Generating on-the-fly spectrogram for segment {segment_id}")
            generate_spectrogram_image(audio_path)

        # Check again that the file exists after generation.
        if not os.path.exists(spectrogram_path):
            current_app.logger.error(f"Failed to generate or find spectrogram for: {spectrogram_path}")
            abort(404)
        
        directory = os.path.dirname(spectrogram_path)
        filename = os.path.basename(spectrogram_path)
        
        return send_from_directory(directory, filename, as_attachment=False)

    except HTTPException:
        raise
    except Exception as e:
        current_app.logger.error(f"Error serving spectrogram for segment {segment_id}: {e}")
        abort(500)
    finally:
        if conn:
            conn.close()

def process_spectrograms_background(app, segments, force_regenerate):
    # App context needed for logger and config access.
    with app.app_context():
        processed_count = 0
        failed_count = 0
        
        print(f"--- Background generation started: {len(segments)} files ---")
        
        for segment_id, audio_path in segments:
            # Call the generation function.
            # It handles existence check and overwrite logic internally.
            if generate_spectrogram_image(audio_path, force_regenerate=force_regenerate):
                processed_count += 1
            else:
                failed_count += 1
                
        print(f"--- Background generation finished. Processed: {processed_count}, Errors: {failed_count} ---")
        # Optional: write to log or send an admin email notification.

@pam_bp.route('/<lang_code>/admin/evaluation/build-spectrograms', methods=['POST'])
@login_required
@role_required('admin')
def admin_build_spectrograms(lang_code):
    """Admin route to trigger asynchronous spectrogram generation."""
    conn = None
    try:
        mode = request.form.get('mode', 'missing')
        force_regenerate = (mode == 'all')
        
        conn = get_pam_db_connection()
        # Fetch all segment file paths.
        segments = conn.execute(text(
            "SELECT id, file_path FROM segments WHERE status != 'archived'"
        )).fetchall()
        
        # Convert RowProxy to plain tuples so they are safe to pass to the thread
        # (connection close has no effect on the copied data).
        segments_data = [(row[0], row[1]) for row in segments]
        
        # --- START IN BACKGROUND ---
        # Use threading to return a response immediately.
        # Pass current_app._get_current_object() so the thread has access to the real app.
        thread = threading.Thread(
            target=process_spectrograms_background,
            args=(current_app._get_current_object(), segments_data, force_regenerate)
        )
        thread.start()
        
        count_msg = f"{len(segments_data)} файлів"
        flash(
            f'Процес генерації спектрограм ({mode}) запущено у фоні для {count_msg}. '
            f'Перевірте консоль сервера або зачекайте кілька хвилин перед оновленням сторінки.',
            'info'
        )
        
    except Exception as e:
        current_app.logger.error(f"Error starting build spectrograms: {e}")
        flash('Помилка запуску процесу.', 'danger')
    finally:
        if conn:
            conn.close()

    return redirect(request.referrer or url_for('pam.pam_admin', lang_code=lang_code))

@pam_bp.route('/<lang_code>/api/pam/evaluation/thresholds')
def api_get_evaluation_thresholds(lang_code):
    """
    API endpoint to fetch a dict of p0.95 threshold values for species.
    Only includes calculations with total_samples > 200.
    Returns: { "scientific_name": threshold_value, ... }
    """
    conn = None
    try:
        conn = get_pam_db_connection()

        # Scope to the selected model (default: reference). Without this filter
        # the per-model evaluation rows (migration 0005) would mix Perch/Nocmig
        # thresholds into this species→threshold map used by the dashboards.
        selected_model_id, _is_ref = _resolve_model_choice(
            request.args.get('model_id', type=int))

        # 1. Does not use is_current.
        # 2. Filters by total_samples > 200.
        # 3. Takes the LATEST qualifying calculation per species to avoid duplicates.
        query = text("""
            WITH RankedEvaluations AS (
                SELECT
                    e.species_id,
                    e.p0_95_threshold,
                    ROW_NUMBER() OVER(PARTITION BY e.species_id ORDER BY e.calculated_at DESC) as rn
                FROM evaluation e
                WHERE e.p0_95_threshold IS NOT NULL
                  AND e.p0_95_threshold > 0
                  AND e.p0_95_threshold < 1
                  AND e.total_samples > 200
                  AND e.model_id = :model_id
            )
            SELECT
                s.scientific_name,
                re.p0_95_threshold
            FROM RankedEvaluations re
            JOIN species s ON re.species_id = s.species_id
            WHERE re.rn = 1
        """)

        db_result = conn.execute(query, {'model_id': selected_model_id}).mappings().fetchall()
        
        # Build {species_name: threshold} dict.
        thresholds = {
            row['scientific_name']: round(row['p0_95_threshold'], 2) 
            for row in db_result
        }
        
        return jsonify(thresholds)
        
    except Exception as e:
        current_app.logger.error(f"Error getting evaluation thresholds: {e}")
        return jsonify({'error': 'Failed to load evaluation thresholds'}), 500
    finally:
        if conn:
            conn.close()

def _ecoregion_code_by_name(conn):
    """{ecoregion name_uk: code}: maps an institution's home region to a code."""
    return {r.name_uk: r.code for r in conn.execute(
        text("SELECT code, name_uk FROM ecoregions")).fetchall()}


def _valid_ecoregion_code(conn, raw):
    """``(code or None, error or None)`` for a region sent by the location form."""
    code = (raw or '').strip() if isinstance(raw, str) else raw
    if not code:
        return None, None
    if conn.execute(text("SELECT 1 FROM ecoregions WHERE code = :c"), {'c': code}).fetchone() is None:
        return None, 'Невідомий екорегіон.'
    return code, None


@pam_bp.route('/<lang_code>/pam/manage-locations')
@login_required
@role_required('pam_verifier')
def manage_pam_locations(lang_code):
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        is_admin = current_user.has_role('admin')

        # 1. Fetch institutions from the main DB. A manager sees only the
        # institutions they manage (since 2026-11-13); a plain verifier sees
        # what they can see, read-only. Only managed institutions are offered
        # in the edit form (since 2026-10-27).
        managed_ids = set(pam_access.manage_institution_ids(current_user))
        if is_admin:
            all_inst_objects = Institution.query.order_by(Institution.name_uk).all()
        elif current_user.has_role('manager'):
            all_inst_objects = pam_access.manage_institutions(current_user)
        else:
            all_inst_objects = pam_access.allowed_institutions(current_user)
        
        # Institution bilingual names: build a name map for the current language.
        if lang_code == 'uk':
            inst_names_map = {i.id: i.name_uk for i in all_inst_objects}
        else:
            inst_names_map = {i.id: (i.name_en or i.name_uk) for i in all_inst_objects}
            
        all_assignable_list = [{'id': i.id, 'name': inst_names_map[i.id]}
                               for i in all_inst_objects
                               if is_admin or i.id in managed_ids]

        # 2. Fetch locations (with both name variants) from the PAM DB.
        loc_query = text("""
            SELECT l.location_id, l.location_name, l.location_name_en, l.lat, l.lon,
                   l.lat_public, l.lon_public, l.ecoregion_code, li.institution_id
            FROM locations l
            LEFT JOIN location_institutions li ON l.location_id = li.location_id
            ORDER BY l.location_name
        """)
        raw_rows = conn.execute(loc_query).fetchall()

        locations_dict = {}
        used_inst_ids = set()

        for row in raw_rows:
            lid = row.location_id
            if lid not in locations_dict:
                # Location bilingual names.
                loc_name = row.location_name
                if lang_code == 'en' and row.location_name_en:
                    loc_name = row.location_name_en
                    
                locations_dict[lid] = {
                    'location_id': lid,
                    'name': loc_name,
                    # Exact or shifted is decided below, once 'editable' is known.
                    '_coords': (row.lat, row.lon, row.lat_public, row.lon_public),
                    'inst_ids': [],
                    'ecoregion': row.ecoregion_code,
                    'has_name_en': bool(row.location_name_en and row.location_name_en.strip())
                }

            if row.institution_id:
                locations_dict[lid]['inst_ids'].append(row.institution_id)
                used_inst_ids.add(row.institution_id)

        # 3. Fetch location–biotope links.
        biotope_links = conn.execute(text("SELECT location_id, biotope_id FROM location_biotopes")).fetchall()
        loc_biotope_map = {}
        for bl in biotope_links:
            loc_biotope_map.setdefault(bl.location_id, []).append(bl.biotope_id)
        for lid, loc in locations_dict.items():
            loc['biotope_ids'] = loc_biotope_map.get(lid, [])

        # 4. Filter to the page's institutions; mark what they may edit (a
        # location of an institution they manage, since 2026-10-27).
        user_inst_ids = _location_page_institution_ids(current_user)
        if is_admin:
            final_locations = list(locations_dict.values())
        else:
            final_locations =[loc for loc in locations_dict.values() if any(i in user_inst_ids for i in loc['inst_ids'])]
        for loc in final_locations:
            loc['editable'] = is_admin or any(i in managed_ids for i in loc['inst_ids'])
            # Exact point only where the person manages the location
            # (coord_privacy.py); a verifier's read-only view gets the shifted one.
            loc['latitude'], loc['longitude'] = shown_coords(loc['editable'], *loc['_coords'])
        for loc in locations_dict.values():
            loc.pop('_coords', None)

        # 5. Institution list for the top filter.
        filter_institutions = [{'id': i_id, 'name': inst_names_map[i_id]}
                               for i_id in used_inst_ids if i_id in inst_names_map]

        # 6. Biotopes list for the form.
        biotopes_result = conn.execute(text("SELECT id, name_ua, name_en FROM biotopes ORDER BY name_ua")).fetchall()
        biotopes = [dict(row._mapping) for row in biotopes_result]

        # 7. Reference data for the service log.
        battery_types = conn.execute(text("SELECT id, name_ua, name_en FROM battery_types ORDER BY name_ua")).fetchall()
        sd_card_statuses = conn.execute(text("SELECT id, name_ua, name_en FROM sd_card_status ORDER BY id")).fetchall()
        visit_purposes = conn.execute(text("SELECT id, name_ua, name_en FROM visit_purposes ORDER BY id")).fetchall()
        device_types = conn.execute(text(DEVICE_TYPES_SQL)).fetchall()

        can_edit = is_admin or bool(managed_ids)

        # 8. Ecoregions (a column of the location since 2026-12-16) and each
        # assignable institution's home region, which seeds a new location.
        ecoregions = all_ecoregions(conn, lang_code)
        code_by_name = _ecoregion_code_by_name(conn)
        institution_regions = {i.id: code_by_name.get(i.ecoregion_uk)
                               for i in all_inst_objects if i.ecoregion_uk}

        return render_template('manage_pam_locations.html',
                               locations=final_locations,
                               biotopes=biotopes,
                               ecoregions=ecoregions,
                               institution_regions=institution_regions,
                               available_institutions=all_assignable_list,
                               filter_institutions=filter_institutions,
                               battery_types=battery_types,
                               sd_card_statuses=sd_card_statuses,
                               visit_purposes=visit_purposes,
                               device_types=device_types,
                               can_edit=can_edit,
                               battery_kept_id=service_forecast.BATTERY_KEPT_TYPE_ID,
                               sd_kept_id=service_forecast.SD_KEPT_STATUS_ID,
                               purpose_install_id=service_forecast.PURPOSE_INSTALL,
                               purpose_removed_id=service_forecast.PURPOSE_REMOVED,
                               purpose_routine_id=service_forecast.PURPOSE_ROUTINE,
                               geoserver_url=current_app.config.get('GEOSERVER_URL', ''))
    finally:
        if conn: conn.close()

@pam_bp.route('/<lang_code>/pam/api/location/<int:location_id>')
@login_required
@role_required('manager')
def get_pam_location_details(lang_code, location_id):
    """API endpoint to fetch details for a specific PAM location."""
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        
        location = conn.execute(text("""
            SELECT location_id, location_name, location_name_en, lat, lon, state_province,
                   ecoregion_code
            FROM locations WHERE location_id = :id
        """), {'id': location_id}).fetchone()
        
        if not location:
            return jsonify({'error': 'Локацію не знайдено.'}), 404
        if not _user_can_edit_pam_location(conn, location_id):
            return jsonify({'error': 'Доступ заборонено'}), 403

        # Biotopes.
        b_ids = conn.execute(text("SELECT biotope_id FROM location_biotopes WHERE location_id = :id"), {'id': location_id}).fetchall()
        
        # Institutions.
        i_ids = conn.execute(text("SELECT institution_id FROM location_institutions WHERE location_id = :id"), {'id': location_id}).fetchall()
        
        return jsonify({
            'id': location.location_id,
            'name': location.location_name,
            'name_en': location.location_name_en or '',
            'state_province': location.state_province or '',
            'ecoregion_code': location.ecoregion_code or '',
            'latitude': float(location.lat),
            'longitude': float(location.lon),
            'biotope_ids': [row[0] for row in b_ids],
            'institution_ids': [row[0] for row in i_ids],
        })
    except Exception as e:
        return jsonify({'error': 'Помилка отримання даних.'}), 500
    finally:
        if conn: conn.close()

@pam_bp.route('/<lang_code>/pam/location/<int:location_id>/coverage')
@login_required
@role_required('pam_verifier')
def pam_location_coverage(lang_code, location_id):
    """Location recording-coverage calendar by day (Idea 10).

    Day coverage = number of distinct hours (0..24) with ≥1 recording. Honest estimate
    without assumptions about recording duration (recordings does not store a duration field).
    """
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        loc = conn.execute(text(
            "SELECT location_id, location_name, location_name_en "
            "FROM locations WHERE location_id = :id"
        ), {'id': location_id}).fetchone()
        if not loc:
            flash('Локацію не знайдено.', 'danger')
            return redirect(url_for('pam.manage_pam_locations', lang_code=lang_code))

        # Access: admin sees everything; otherwise the location must belong to the user's institution.
        if not current_user.has_role('admin'):
            user_inst_ids = pam_access.allowed_institution_ids(current_user)
            allowed = False
            if user_inst_ids:
                allowed = conn.execute(text(
                    "SELECT 1 FROM location_institutions "
                    "WHERE location_id = :id AND institution_id = ANY(:insts) LIMIT 1"
                ), {'id': location_id, 'insts': user_inst_ids}).fetchone()
            if not allowed:
                flash('Немає доступу до цієї локації.', 'danger')
                return redirect(url_for('pam.manage_pam_locations', lang_code=lang_code))

        rows = conn.execute(text(
            "SELECT DATE(datetime_start) AS day, COUNT(*) AS cnt, "
            "SUM(duration_minutes) AS minutes "
            "FROM recordings WHERE location_id = :id "
            "AND datetime_start IS NOT NULL "
            "GROUP BY day ORDER BY day"
        ), {'id': location_id}).fetchall()
        day_data = {r.day: {'count': r.cnt, 'minutes': float(r.minutes or 0)} for r in rows}

        mode = request.args.get('mode', 'all')
        if mode not in ('all', 'aggregated'):
            mode = 'all'
        from .utils import build_coverage_calendar, COVERAGE_GOOD_HOURS
        coverage = build_coverage_calendar(day_data, mode=mode)

        loc_name = loc.location_name
        if lang_code == 'en' and loc.location_name_en:
            loc_name = loc.location_name_en

        return render_template(
            'pam_location_coverage.html',
            location_id=location_id,
            location_name=loc_name,
            coverage=coverage,
            good_threshold_hours=COVERAGE_GOOD_HOURS,
        )
    except Exception as e:
        current_app.logger.error(f"PAM coverage page error: {e}", exc_info=True)
        flash('Помилка завантаження календаря покриття.', 'danger')
        return redirect(url_for('pam.manage_pam_locations', lang_code=lang_code))
    finally:
        if conn:
            conn.close()


@pam_bp.route('/<lang_code>/pam/api/location/create', methods=['POST'])
@login_required
@role_required('admin', 'manager')
def api_create_pam_location(lang_code):
    """API endpoint to manually create a new PAM location."""
    g.lang_code = lang_code
    conn = None
    try:
        data = request.json
        name = (data.get('name') or '').strip()
        name_en = (data.get('name_en') or '').strip() or None
        lat = data.get('lat')
        lon = data.get('lon')
        institution_ids = data.get('institution_ids', [])
        biotope_ids = data.get('biotope_ids', [])

        if not name or lat is None or lon is None:
            return jsonify({'success': False, 'error': 'Назва та координати обов\'язкові.'}), 400

        try:
            lat = float(lat)
            lon = float(lon)
        except (ValueError, TypeError):
            return jsonify({'success': False, 'error': 'Некоректні координати.'}), 400

        is_admin = current_user.has_role('admin')
        user_inst_ids = pam_access.manage_institution_ids(current_user)

        # An institution is mandatory: a location outside every institution of
        # its creator disappears from their list at once (since 2026-11-02).
        if not institution_ids:
            return jsonify({'success': False, 'error': 'Оберіть установу.'}), 400
        if not is_admin and not all(i_id in user_inst_ids for i_id in institution_ids):
            return jsonify({'success': False, 'error': 'Доступ заборонено: можна призначати лише свої установи.'}), 403

        state_province = (data.get('state_province') or '').strip() or None

        conn = get_pam_db_connection()
        # Region: what the form sent, else the one home region the chosen
        # institutions agree on (since 2026-12-16).
        if 'ecoregion_code' in data:
            ecoregion_code, error = _valid_ecoregion_code(conn, data.get('ecoregion_code'))
            if error:
                return jsonify({'success': False, 'error': error}), 400
        else:
            ecoregion_code = code_for_institutions(
                Institution.query.filter(Institution.id.in_(institution_ids)).all(),
                _ecoregion_code_by_name(conn))
        conn.rollback()  # end the transaction the reads above autobegan
        with conn.begin():
            # New locations are private (visibility_level = 1), as in camera
            # traps: anonymous visitors see only public locations, everyone
            # else adds the locations of their own institutions. Until
            # 2026-11-27 this was 0, which made every recorder public.
            result = conn.execute(text("""
                INSERT INTO locations
                    (location_name, location_name_en, lat, lon, geom, visibility_level, state_province,
                     ecoregion_code, created_at)
                VALUES
                    (:name, :name_en, :lat, :lon,
                     ST_SetSRID(ST_MakePoint(:lon, :lat), 4326),
                     1, :state_province, :ecoregion_code, NOW())
                RETURNING location_id
            """), {
                'name': name, 'name_en': name_en,
                'lat': lat, 'lon': lon,
                'state_province': state_province,
                'ecoregion_code': ecoregion_code,
            })
            new_location_id = result.fetchone()[0]

            if institution_ids:
                conn.execute(
                    text("INSERT INTO location_institutions (location_id, institution_id) VALUES (:l_id, :i_id)"),
                    [{'l_id': new_location_id, 'i_id': i_id} for i_id in institution_ids]
                )

            if biotope_ids:
                conn.execute(
                    text("INSERT INTO location_biotopes (location_id, biotope_id) VALUES (:l_id, :b_id)"),
                    [{'l_id': new_location_id, 'b_id': b_id} for b_id in biotope_ids]
                )

        current_app.logger.info(
            f"User {current_user.username} created new PAM location '{name}' (id={new_location_id})"
        )
        return jsonify({'success': True, 'location_id': new_location_id,
                        'ecoregion_code': ecoregion_code, 'message': 'Локацію успішно створено!'})
    except Exception as e:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.error(f"Error creating PAM location: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Помилка сервера при створенні локації.'}), 500
    finally:
        if conn:
            conn.close()


@pam_bp.route('/<lang_code>/pam/api/update-location/<int:location_id>', methods=['POST'])
@login_required
@role_required('manager')
def update_pam_location(lang_code, location_id):
    conn = None
    try:
        data = request.json
        conn = get_pam_db_connection()
        new_inst_ids = data.get('institution_ids', [])
        is_admin = current_user.has_role('admin')
        user_inst_ids = pam_access.manage_institution_ids(current_user)

        if not is_admin and not all(i_id in user_inst_ids for i_id in new_inst_ids):
            return jsonify({'success': False, 'error': 'Доступ заборонено'}), 403
        if not _user_can_edit_pam_location(conn, location_id):
            return jsonify({'success': False, 'error': 'Доступ заборонено'}), 403
        if not (data.get('name') or '').strip():
            return jsonify({'success': False, 'error': 'Вкажіть назву локації.'}), 400
        # A manager's save rewrites only their own institution rows, so an empty
        # list would strip the location from every institution they manage.
        if not is_admin and not new_inst_ids:
            return jsonify({'success': False, 'error': 'Оберіть установу.'}), 400
        # The region is changed only when the form sends it (since 2026-12-16).
        update_region = 'ecoregion_code' in data
        if update_region:
            ecoregion_code, error = _valid_ecoregion_code(conn, data.get('ecoregion_code'))
            if error:
                return jsonify({'success': False, 'error': error}), 400
        update_biotopes = 'biotope_ids' in data
        if update_biotopes:
            try:
                biotope_ids = sorted({int(b) for b in (data.get('biotope_ids') or [])})
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'Невідомий біотоп.'}), 400
            if biotope_ids:
                known = {r[0] for r in conn.execute(
                    text("SELECT id FROM biotopes WHERE id = ANY(:ids)"), {'ids': biotope_ids})}
                if known != set(biotope_ids):
                    return jsonify({'success': False, 'error': 'Невідомий біотоп.'}), 400

        # The access check above ran a SELECT, which autobegins a transaction
        # on this connection; begin() would then raise InvalidRequestError
        # (rid 987dfa55b521, 2026-12-09). End the read-only one first.
        conn.rollback()
        with conn.begin():
            # Update location names.
            conn.execute(text("UPDATE locations SET location_name = :n, location_name_en = :ne WHERE location_id = :id"),
                         {'n': data.get('name'), 'ne': data.get('name_en'), 'id': location_id})
            if update_region:
                conn.execute(text("UPDATE locations SET ecoregion_code = :c WHERE location_id = :id"),
                             {'c': ecoregion_code, 'id': location_id})
            # Biotopes were saved only on create until 2026-12-16: an edit said
            # "Оновлено" and dropped them. Replaced only when the form sends them.
            if update_biotopes:
                conn.execute(text("DELETE FROM location_biotopes WHERE location_id = :id"),
                             {'id': location_id})
                if biotope_ids:
                    conn.execute(text("INSERT INTO location_biotopes (location_id, biotope_id) "
                                      "VALUES (:l_id, :b_id)"),
                                 [{'l_id': location_id, 'b_id': b_id} for b_id in biotope_ids])

            # Update institution links in the PAM DB (overwrite IDs).
            if is_admin:
                conn.execute(text("DELETE FROM location_institutions WHERE location_id = :id"), {'id': location_id})
            else:
                conn.execute(text("DELETE FROM location_institutions WHERE location_id = :id AND institution_id = ANY(:u_ids)"),
                             {'id': location_id, 'u_ids': user_inst_ids})
            
            if new_inst_ids:
                conn.execute(text("INSERT INTO location_institutions (location_id, institution_id) VALUES (:l_id, :i_id)"),
                             [{'l_id': location_id, 'i_id': i_id} for i_id in new_inst_ids])

        return jsonify({'success': True, 'message': 'Оновлено'})
    finally:
        if conn: conn.close()


@pam_bp.route('/<lang_code>/pam/api/location/<int:location_id>/delete', methods=['POST'])
@login_required
@role_required('manager')
def delete_pam_location(lang_code, location_id):
    """Delete a location created by mistake (since 2026-11-02).

    Refused once recordings or service visits exist: those are data, and the
    location is what ties them to a place.
    """
    conn = None
    try:
        conn = get_pam_db_connection()
        if not _user_can_edit_pam_location(conn, location_id):
            return jsonify({'success': False, 'error': 'Доступ заборонено'}), 403

        if conn.execute(text("SELECT 1 FROM recordings WHERE location_id = :id LIMIT 1"),
                        {'id': location_id}).fetchone() is not None:
            return jsonify({'success': False, 'code': 'has_data',
                            'error': 'На локацію вже завантажено дані, видалити її не можна.'}), 409
        if conn.execute(text("SELECT 1 FROM service_visits WHERE location_id = :id LIMIT 1"),
                        {'id': location_id}).fetchone() is not None:
            return jsonify({'success': False, 'code': 'has_service_log',
                            'error': 'Для локації є записи журналу обслуговування, видалити її не можна.'}), 409

        conn.rollback()  # end the transaction the checks above autobegan
        with conn.begin():
            conn.execute(text("DELETE FROM location_biotopes WHERE location_id = :id"), {'id': location_id})
            conn.execute(text("DELETE FROM location_institutions WHERE location_id = :id"), {'id': location_id})
            conn.execute(text("DELETE FROM locations WHERE location_id = :id"), {'id': location_id})

        current_app.logger.info(f"User {current_user.username} deleted PAM location id={location_id}")
        return jsonify({'success': True, 'message': 'Локацію видалено'})
    except Exception as e:
        current_app.logger.error(f"Error deleting PAM location {location_id}: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Помилка сервера при видаленні локації.'}), 500
    finally:
        if conn: conn.close()

@pam_bp.route('/<lang_code>/admin/evaluation/convert-to-flac', methods=['POST'])
@login_required
@role_required('admin')
def admin_convert_to_flac(lang_code):
    """Admin route to convert WAV segments to FLAC."""
    from .pam_evaluation_utils import convert_wav_to_flac
    
    try:
        current_app.logger.info(f"WAV to FLAC conversion started by admin {current_user.username}")
        
        result = convert_wav_to_flac()
        
        if result['success']:
            flash(
                f"Конвертацію завершено! Успішно: {result['converted_count']}, помилок: {result['failed_count']}. "
                f"{result.get('message', '')}",
                'success'
            )
            
            if result['errors']:
                error_count = len(result['errors'])
                flash(f'Під час конвертації виникло {error_count} помилок. Деталі див. у логах.', 'warning')
        else:
            flash(f"Помилка конвертації: {result.get('error', 'Невідома помилка')}", 'danger')
        
    except Exception as e:
        current_app.logger.error(f"Error in admin convert to flac: {e}")
        flash('Неспідівана помилка під час конвертації файлів.', 'danger')
    
    return redirect(url_for('pam.pam_admin', lang_code=lang_code))

@pam_bp.route('/<lang_code>/api/pam/verification/top-verifiers')
@login_required
@role_required('pam_verifier')
def api_top_verifiers(lang_code):
    """API endpoint to fetch the top verifiers ranking based on active filters."""
    conn = None
    try:
        conn = get_pam_db_connection()
        
        # Apply the same filters as for segments.
        species_id = request.args.get('species_id', type=int)
        status = request.args.get('status', 'all')
        
        # Base query.
        base_query = """
            SELECT 
                sv.user_id,
                COUNT(sv.id) as verification_count
            FROM segment_verifications sv
            JOIN segments seg ON sv.segment_id = seg.id
        """
        
        conditions = []
        params = {}
        
        if species_id:
            conditions.append("seg.species_id = :species_id")
            params['species_id'] = species_id
            
        if status != 'all':
            conditions.append("seg.status = :status")
            params['status'] = status
            
        where_clause = ""
        if conditions:
            where_clause = "WHERE " + " AND ".join(conditions)
            
        # Assemble the final query.
        query = text(f"""
            {base_query}
            {where_clause}
            GROUP BY sv.user_id
            ORDER BY verification_count DESC
            LIMIT 10
        """)
        
        # Execute query against PAM_DB.
        db_results = conn.execute(query, params).fetchall()
        
        if not db_results:
            return jsonify({'verifiers': []})

        # Two-step process:
        # 1. Fetched user IDs and statistics from PAM_DB.
        # 2. Now fetch usernames from the main database.
        user_ids = [row[0] for row in db_results]
        
        # Query the main database for usernames via the User model.
        users = User.query.filter(User.id.in_(user_ids)).all()
        user_map = {u.id: u.username for u in users}

        # Build the final result.
        verifiers_data = []
        for user_id, count in db_results:
            username = user_map.get(user_id, f'User #{user_id}')
            verifiers_data.append({
                'username': username,
                'verifications_count': count,
                # Import accounts ("system (import)") are not people; the page mutes them.
                'is_system': username.lower().startswith('system'),
            })

        return jsonify({'verifiers': verifiers_data})

    except Exception as e:
        current_app.logger.error(f"Error getting top verifiers: {e}")
        return jsonify({'error': 'Помилка отримання рейтингу'}), 500
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/pam/trends')
def pam_trends(lang_code):
    """Render the multi-year species trend visualisation page."""
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        
        # Fetch species that have calculated trends.
        species_query = text("""
            SELECT DISTINCT s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en
            FROM species s
            JOIN species_yearly_trends t ON s.species_id = t.species_id
            ORDER BY s.scientific_name
        """)
        species_result = conn.execute(species_query).fetchall()

        available_species = []
        for row in species_result:
            display_name = row.scientific_name
            if lang_code == 'uk' and row.common_name_uk:
                display_name = f"{row.common_name_uk} ({row.scientific_name})"
            elif lang_code == 'en' and row.common_name_en:
                display_name = f"{row.common_name_en} ({row.scientific_name})"
            available_species.append({'id': row.species_id, 'text': display_name})

        # Fetch available years.
        years_query = text("SELECT DISTINCT year FROM species_yearly_trends ORDER BY year DESC")
        available_years = [row[0] for row in conn.execute(years_query).fetchall()]
        
        start_year = available_years[-1] if available_years else datetime.now().year
        end_year = available_years[0] if available_years else datetime.now().year

        return render_template('pam_yearly_trends.html',
                               available_species=available_species,
                               available_years=available_years,
                               start_year=start_year,
                               end_year=end_year)

    except Exception as e:
        current_app.logger.error(f"Error loading PAM trends page: {e}", exc_info=True)
        flash('Помилка завантаження сторінки аналізу трендів.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/api/pam/yearly-trends')
def api_pam_yearly_trends(lang_code):
    """API endpoint to fetch data for the multi-year dynamics chart."""
    g.lang_code = lang_code
    conn = None
    try:
        species_id = request.args.get('species_id', type=int)
        start_year = request.args.get('start_year', type=int)
        end_year = request.args.get('end_year', type=int)

        if not all([species_id, start_year, end_year]):
            return jsonify({'error': 'Missing required parameters'}), 400

        conn = get_pam_db_connection()
        
        query = text("""
            SELECT year, mean_rai, lower_ci, upper_ci
            FROM species_yearly_trends
            WHERE species_id = :species_id 
              AND year BETWEEN :start_year AND :end_year
            ORDER BY year ASC
        """)
        
        result = conn.execute(query, {
            'species_id': species_id,
            'start_year': start_year,
            'end_year': end_year
        }).mappings().fetchall()
        
        # Convert result rows to a list of dicts for JSON serialisation.
        trend_data = [dict(row) for row in result]
        
        return jsonify(trend_data)

    except Exception as e:
        current_app.logger.error(f"Error in yearly trends API: {e}", exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/pam/species-dashboard')
def pam_species_dashboard(lang_code):
    """Render the PAM species detailed analysis page (seasonal + annual dynamics)."""
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        
        # Fetch species that have calculated data in both tables.
        species_query = text("""
            SELECT DISTINCT s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en
            FROM species s
            JOIN species_yearly_trends t ON s.species_id = t.species_id
            WHERE EXISTS (SELECT 1 FROM analysis_intermediate ai WHERE ai.species_id = s.species_id)
            ORDER BY s.scientific_name
        """)
        species_result = conn.execute(species_query).fetchall()

        available_species = []
        for row in species_result:
            display_name = row.scientific_name
            if lang_code == 'uk' and row.common_name_uk:
                display_name = f"{row.common_name_uk} ({row.scientific_name})"
            elif lang_code == 'en' and row.common_name_en:
                display_name = f"{row.common_name_en} ({row.scientific_name})"
            available_species.append({'id': row.species_id, 'text': display_name})

        # Fetch available years from trends.
        years_query = text("SELECT DISTINCT year FROM species_yearly_trends ORDER BY year ASC")
        available_years = [row[0] for row in conn.execute(years_query).fetchall()]
        
        start_year = available_years[0] if available_years else datetime.now().year - 5
        end_year = available_years[-1] if available_years else datetime.now().year

        # IMPORTANT: render pam_species_dashboard.html.
        return render_template('pam_species_dashboard.html',
                               available_species=available_species,
                               available_years=available_years,
                               start_year=start_year,
                               end_year=end_year)

    except Exception as e:
        current_app.logger.error(f"Error loading PAM species dashboard page: {e}", exc_info=True)
        flash('Помилка завантаження сторінки детального аналізу.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))
    finally:
        if conn:
            conn.close()

@pam_bp.route('/<lang_code>/api/pam/species-dynamics')
def api_pam_species_dynamics(lang_code):
    """
    API for retrieving trend data scoped by institution.
    """
    g.lang_code = lang_code
    conn = None
    try:
        species_id = request.args.get('species_id', type=int)
        start_year = request.args.get('start_year', type=int)
        end_year = request.args.get('end_year', type=int)
        
        # Fetch institution ID parameter if provided.
        inst_param = request.args.get('institution_id')
        institution_id = int(inst_param) if inst_param and inst_param.isdigit() else None

        if not all([species_id, start_year, end_year]):
            return jsonify({'error': 'Missing required parameters'}), 400

        conn = get_pam_db_connection()
        params = {
            'species_id': species_id,
            'start_year': start_year,
            'end_year': end_year
        }
        
        # --- 1. Seasonal activity (dynamic calculation) ---
        # analysis_intermediate is tied to location_id.
        # Filter via JOIN when an institution is selected.
        seasonal_join = ""
        seasonal_where = ""
        
        if institution_id is not None:
            seasonal_join = "JOIN location_institutions li ON ai.location_id = li.location_id"
            seasonal_where = "AND li.institution_id = :inst_id"
            params['inst_id'] = institution_id

        seasonal_query = text(f"""
            SELECT ai.year, ai.month, SUM(ai.detection_count) as count
            FROM analysis_intermediate ai
            {seasonal_join}
            WHERE ai.species_id = :species_id 
              AND ai.year BETWEEN :start_year AND :end_year
              {seasonal_where}
            GROUP BY ai.year, ai.month 
            ORDER BY ai.year, ai.month
        """)
        seasonal_result = conn.execute(seasonal_query, params).mappings().fetchall()
        seasonal_data = [dict(row) for row in seasonal_result]
        
        # --- 2. Yearly trend (pre-calculated data) ---
        # Select global trend (IS NULL) or institution-specific (= id).
        trend_condition = "institution_id IS NULL" if institution_id is None else "institution_id = :inst_id"
        
        yearly_query = text(f"""
            SELECT year, mean_rai, lower_ci, upper_ci
            FROM species_yearly_trends
            WHERE species_id = :species_id 
              AND year BETWEEN :start_year AND :end_year
              AND {trend_condition}
            ORDER BY year ASC
        """)
        yearly_result = conn.execute(yearly_query, params).mappings().fetchall()
        yearly_data = [{'year': r['year'], 'mean_dr_index': r['mean_rai'], 'lower_ci': r['lower_ci'], 'upper_ci': r['upper_ci']} for r in yearly_result]
        
        # --- 3. Biotope activity (pre-calculated data) ---
        biotope_condition = "sba.institution_id IS NULL" if institution_id is None else "sba.institution_id = :inst_id"

        biotope_query = text(f"""
            SELECT
                sba.year,
                sba.detection_count,
                sba.effort_hours,
                CASE WHEN :lang = 'uk' THEN b.name_ua ELSE b.name_en END as biotope_name
            FROM species_biotope_yearly_activity sba
            JOIN biotopes b ON sba.biotope_id = b.id
            WHERE sba.species_id = :species_id 
              AND sba.year BETWEEN :start_year AND :end_year
              AND {biotope_condition}
            ORDER BY sba.year, biotope_name
        """)
        biotope_result = conn.execute(biotope_query, {**params, "lang": lang_code}).mappings().fetchall()
        
        biotope_data = []
        for row in biotope_result:
            data_point = dict(row)
            count = data_point.get('detection_count', 0)
            effort = data_point.get('effort_hours', 0)
            relative_activity = (count / effort) if effort > 0 else 0
            data_point['relative_activity'] = relative_activity
            biotope_data.append(data_point)

        return jsonify({
            'seasonal_activity': seasonal_data, 
            'yearly_trend': yearly_data,
            'biotope_activity': biotope_data
        })

    except Exception as e:
        current_app.logger.error(f"Error in PAM species dynamics API: {e}", exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500
    finally:
        if conn:
            conn.close()

            
@pam_bp.route('/<lang_code>/pam/data-export')
@login_required
@role_required('analyst')
def pam_data_export(lang_code):
    """Data export page; filters are loaded dynamically via API."""
    g.lang_code = lang_code
    if not has_pam_export_access():
        flash('У вас немає прав на експорт даних PAM.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))
    try:
        # Institutions available to the current user.
        # Admin sees all; others see only institutions flagged can_export.
        is_admin = current_user.has_role('admin')
        if is_admin:
            all_inst = Institution.query.order_by(Institution.name_uk).all()
        else:
            all_inst = pam_access.export_institutions(current_user)
        institutions = [
            {
                'id': i.id,
                'name': i.name_uk if lang_code == 'uk' else (i.name_en or i.name_uk),
            }
            for i in all_inst
        ]
        return render_template('pam_data_export.html', institutions=institutions)
    except Exception as e:
        current_app.logger.error(f"Error loading Data export page: {e}", exc_info=True)
        flash('Помилка завантаження сторінки експорту.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))
    
@pam_bp.route('/<lang_code>/api/pam/get-taxonomic-filters')
@login_required
@role_required('pam_verifier')
def api_get_taxonomic_filters(lang_code):
    conn = None
    try:
        conn = get_pam_db_connection()
        p = {
            'class': request.args.get('class'),
            'order': request.args.get('order'),
            'family': request.args.get('family'),
            'genus': request.args.get('genus'),
        }

        def fetch_distinct(column, filter_by):
            conditions = [f"s.{column} IS NOT NULL"]
            params = {}
            for key, value in filter_by.items():
                if value:
                    db_column = 'order_rank' if key == 'order' else key
                    conditions.append(f"s.{db_column} = :{key}")
                    params[key] = value
            
            where_clause = "WHERE " + " AND ".join(conditions)
            query = text(f"SELECT DISTINCT s.{column} FROM species s {where_clause} ORDER BY s.{column}")
            return [row[0] for row in conn.execute(query, params).fetchall()]

        response_data = {
            'classes': fetch_distinct('class', {}),
            'orders': fetch_distinct('order_rank', {'class': p['class']}),
            'families': fetch_distinct('family', {'class': p['class'], 'order': p['order']}),
            'genera': fetch_distinct('genus', {'class': p['class'], 'order': p['order'], 'family': p['family']}),
        }
        
        species_filters = {k: v for k, v in p.items() if v}
        response_data['species'] = fetch_distinct_species(conn, lang_code, species_filters)
        
        return jsonify(response_data)
    except Exception as e:
        current_app.logger.error(f"Error fetching taxonomic filters: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load filter data'}), 500
    finally:
        if conn:
            conn.close()

def fetch_distinct_species(conn, lang_code, filters):
    conditions = []
    params = {}
    for key, value in filters.items():
        if value:
            db_column = 'order_rank' if key == 'order' else key
            conditions.append(f"s.{db_column} = :{key}")
            params[key] = value

    where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""
    query = text(f"""
        SELECT s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en
        FROM species s {where_clause} ORDER BY s.scientific_name
    """)
    result = conn.execute(query, params).fetchall()
    
    species_list = []
    for row in result:
        display_name = row.scientific_name
        if lang_code == 'uk' and row.common_name_uk:
            display_name = f"{row.common_name_uk} ({row.scientific_name})"
        elif lang_code == 'en' and row.common_name_en:
            display_name = f"{row.common_name_en} ({row.scientific_name})"
        species_list.append({'id': row.species_id, 'text': display_name})
    return species_list

@pam_bp.route('/<lang_code>/api/pam/data-preview')
@login_required
@role_required('analyst')
def api_data_preview(lang_code):
    """API endpoint to preview export data (returns up to 20 rows)."""
    if not has_pam_export_access():
        abort(403)
    try:
        filters = {
            'species_ids': [int(sid) for sid in request.args.get('species_ids', '').split(',') if sid],
            'genus': request.args.get('genus'),
            'family': request.args.get('family'),
            'order': request.args.get('order'),
            'class': request.args.get('class'),
            'start_date': request.args.get('start_date'),
            'end_date': request.args.get('end_date'),
            'confidence': float(request.args.get('confidence', 0.75)),
            # Multi-select institution filter: '1,2,3' → [1, 2, 3].
            'institution_ids': [int(i) for i in request.args.get('institution_ids', '').split(',') if i.strip().isdigit()],
            'export_mode': request.args.get('export_mode', 'standard'),
            'aggregation': request.args.get('aggregation', 'none'),
            'aggregation_minutes': request.args.get('aggregation_minutes', 60),  # Default: 60 min.
            'institution_code': request.args.get('institution_code', 'RSNR'),
            'detector_name': request.args.get('detector_name', 'BirdNET')
        }
        
        result = get_occurrence_data(filters, limit=20)
        
        return jsonify({
            'preview_data': result['data'],
            'total_count': result['total_count']
        })
    except ValueError as e:
        # Bad or missing filter values are the caller's mistake, not a server
        # failure — answering 500 hid a plain "no dates given" behind an alarm.
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"Preview error: {e}")
        return jsonify({'error': 'Помилка на сервері при підготовці даних.'}), 500

@pam_bp.route('/<lang_code>/api/pam/data-download')
@login_required
@role_required('analyst')
def api_data_download(lang_code):
    if not has_pam_export_access():
        abort(403)
    try:
        filters = {
            'species_ids': [int(sid) for sid in request.args.get('species_ids', '').split(',') if sid],
            'genus': request.args.get('genus'),
            'family': request.args.get('family'),
            'order': request.args.get('order'),
            'class': request.args.get('class'),
            'start_date': request.args.get('start_date'),
            'end_date': request.args.get('end_date'),
            'confidence': float(request.args.get('confidence', 0.75)),
            # Multi-select institution filter.
            'institution_ids': [int(i) for i in request.args.get('institution_ids', '').split(',') if i.strip().isdigit()],
            'export_mode': request.args.get('export_mode', 'standard'),
            'aggregation': request.args.get('aggregation', 'none'),
            'aggregation_minutes': request.args.get('aggregation_minutes', 60),
            'institution_code': request.args.get('institution_code', 'RSNR'),
            'detector_name': request.args.get('detector_name', 'BirdNET')
        }
        
        result = get_occurrence_data(filters, limit=None)
        data = result['data']

        if not data:
            return "Дані за вибраними критеріями не знайдено.", 404
            
        output = io.StringIO()
        if data:
            writer = csv.DictWriter(output, fieldnames=data[0].keys())
            writer.writeheader()
            writer.writerows(data)
            
        output.seek(0)
        return Response(output, mimetype="text/csv", headers={"Content-Disposition": "attachment;filename=occurrence_data_export.csv"})
    except ValueError as e:
        return str(e), 400
    except Exception as e:
        current_app.logger.error(f"Download error: {e}")
        return "Помилка на сервері при генерації файлу.", 500

@pam_bp.route('/<lang_code>/pam/yearly-table')
def pam_yearly_table(lang_code):
    """Render the yearly trends table page (page frame only; filters loaded via API)."""
    g.lang_code = lang_code
    try:
        # Years are no longer loaded here; the API handles that.
        return render_template('pam_yearly_table.html')
    except Exception as e:
        current_app.logger.error(f"Error loading PAM trends page: {e}", exc_info=True)
        flash('Помилка завантаження сторінки аналізу трендів.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))

@pam_bp.route('/<lang_code>/api/pam/get-trends-filters')
def api_get_trends_filters(lang_code):
    """API endpoint to fetch filter data for the Trends / Overview page."""
    conn = None
    try:
        conn = get_pam_db_connection()
        
        # 1. Collect parameters.
        institution_id = _dashboard_institution_filter()
        
        p = {
            'start_year': request.args.get('start_year', type=int),
            'end_year': request.args.get('end_year', type=int),
            'locations': [int(id) for id in request.args.get('locations', '').split(',') if id],
            'biotopes': [int(id) for id in request.args.get('biotopes', '').split(',') if id],
            'class': request.args.get('class'),
            'order': request.args.get('order'),
            'family': request.args.get('family'),
            'genus': request.args.get('genus')
        }

        # 2. Base access rights + selected institution.
        user_inst_ids = pam_access.allowed_institution_ids(current_user)
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        
        # Use the universal institution filter helper.
        inst_condition, inst_params = get_institution_filter(user_inst_ids, is_admin, selected_inst_id=institution_id)
        
        # 3. Fetch available institutions (for the dropdown).
        # Honours access rights but ignores selected_institution so switching is possible.
        base_access_cond, base_access_params = get_institution_filter(user_inst_ids, is_admin)
        
        inst_query = f"""
            SELECT DISTINCT i.id, i.name_uk, i.name_en, i.code
            FROM institutions i
            JOIN location_institutions li ON i.id = li.institution_id
            JOIN locations l ON li.location_id = l.location_id
            JOIN recordings r ON l.location_id = r.location_id
            WHERE {base_access_cond}
            ORDER BY i.name_uk
        """
        inst_result = conn.execute(text(inst_query), base_access_params).mappings().fetchall()
        institutions = []
        for row in inst_result:
            name = row['name_uk'] if lang_code == 'uk' and row['name_uk'] else row['name_en']
            institutions.append({'id': row['id'], 'text': name})

        # 4. Years (filtered by institution).
        # Append inst_condition to the years query.
        years_query = text(f"""
            SELECT DISTINCT EXTRACT(YEAR FROM r.datetime_start)::integer as year 
            FROM recordings r
            JOIN locations l ON r.location_id = l.location_id
            WHERE r.datetime_start IS NOT NULL 
            AND {inst_condition}
            ORDER BY year DESC
        """)
        all_years = [row.year for row in conn.execute(years_query, inst_params).fetchall()]
        
        response_data = {
            'years': all_years,
            'institutions': institutions,
            'ecoregions': _dashboard_ecoregions(conn, lang_code, base_access_cond, base_access_params),
        }

        # --- Prepare conditions for cascading filters. ---
        base_joins = " FROM recordings r JOIN locations l ON r.location_id = l.location_id "
        base_conditions = [inst_condition]
        params = inst_params.copy()

        if p['start_year'] and p['end_year']:
            base_conditions.append("EXTRACT(YEAR FROM r.datetime_start) BETWEEN :start_year AND :end_year")
            params['start_year'] = p['start_year']
            params['end_year'] = p['end_year']

        # 5. Biotopes.
        biotope_params = params.copy()
        biotope_joins = base_joins + " JOIN location_biotopes lb ON l.location_id = lb.location_id "
        biotope_conditions = base_conditions.copy()
        if p['locations']:
            biotope_conditions.append("l.location_id = ANY(:locations)")
            biotope_params['locations'] = p['locations']
        
        where_clause = " WHERE " + " AND ".join(biotope_conditions)
        biotopes_query = text(f"""
            SELECT DISTINCT b.id, b.name_ua, b.name_en
            {biotope_joins}
            JOIN biotopes b ON lb.biotope_id = b.id
            {where_clause} ORDER BY b.name_ua
        """)
        biotopes_result = conn.execute(biotopes_query, biotope_params).mappings().fetchall()
        response_data['biotopes'] = [{'id': r['id'], 'text': r['name_ua'] if lang_code == 'uk' else r['name_en']} for r in biotopes_result]

        # 6. Locations.
        location_params = params.copy()
        location_joins = base_joins
        location_conditions = base_conditions.copy()
        if p['biotopes']:
            location_joins += " JOIN location_biotopes lb ON l.location_id = lb.location_id "
            location_conditions.append("lb.biotope_id = ANY(:biotopes)")
            location_params['biotopes'] = p['biotopes']
            
        where_clause = " WHERE " + " AND ".join(location_conditions)
        locations_query = text(f"""
            SELECT DISTINCT l.location_id, l.location_name, l.location_name_en
            {location_joins} {where_clause} ORDER BY l.location_name
        """)
        locations_result = conn.execute(locations_query, location_params).mappings().fetchall()
        response_data['locations'] = [{'id': r['location_id'], 'text': r['location_name'] if lang_code != 'en' or not r['location_name_en'] else r['location_name_en']} for r in locations_result]

        # 7. Taxonomy. species is not directly linked to recordings in this context;
        # taxa are returned globally or filtered via recordings->detections->species (expensive JOIN).
        # Using "available species" logic for now; strict per-institution filtering would require joining detections.
        
        def fetch_distinct_taxa(column, filter_by):
            taxa_conditions = [f"s.{column} IS NOT NULL"]
            taxa_params = {}
            for key, value in filter_by.items():
                if value:
                    db_column = 'order_rank' if key == 'order' else key
                    taxa_conditions.append(f"s.{db_column} = :{key}")
                    taxa_params[key] = value
            where_clause = "WHERE " + " AND ".join(taxa_conditions)
            query = text(f"SELECT DISTINCT s.{column} FROM species s {where_clause} ORDER BY s.{column}")
            return [row[0] for row in conn.execute(query, taxa_params).fetchall()]
        
        response_data['classes'] = fetch_distinct_taxa('class', {})
        response_data['orders'] = fetch_distinct_taxa('order_rank', {'class': p['class']})
        response_data['families'] = fetch_distinct_taxa('family', {'class': p['class'], 'order': p['order']})
        response_data['genera'] = fetch_distinct_taxa('genus', {'class': p['class'], 'order': p['order'], 'family': p['family']})

        return jsonify(response_data)
        
    except Exception as e:
        current_app.logger.error(f"Error fetching trends filters: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load filter data'}), 500
    finally:
        if conn: conn.close()


@pam_bp.route('/<lang_code>/api/pam/yearly-trends-table')
def api_yearly_trends_table(lang_code):
    conn = None
    try:
        # 1. Parameters.
        start_year = request.args.get('start_year', type=int)
        end_year = request.args.get('end_year', type=int)
        confidence = request.args.get('confidence', 0.95, type=float)
        min_detections = request.args.get('min_detections', 5, type=int)
        
        # Handle multi-select institution parameter.
        inst_ids_param = request.args.get('institution_id', '')
        inst_ids = [int(i) for i in inst_ids_param.split(',') if i.strip().isdigit()]
        
        location_ids = [int(id) for id in request.args.get('locations', '').split(',') if id] or None
        biotope_ids = [int(id) for id in request.args.get('biotopes', '').split(',') if id] or None
        
        if not all([start_year, end_year]): return jsonify({'error': 'Years required.'}), 400
        params = {'start_year': start_year, 'end_year': end_year, 'confidence': confidence}

        conn = get_pam_db_connection()

        # --- Access and institution filter ---
        # Same rule as the other PAM dashboards: public locations plus the
        # viewer's institutions (admin: all), narrowed by the selection. Until
        # 2026-12-14 this table had no access check at all, so anyone saw
        # private locations of every institution. EXISTS instead of a join also
        # stops a location of two selected institutions being counted twice.
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        user_inst_ids = (pam_access.allowed_institution_ids(current_user)
                         if current_user.is_authenticated else [])
        access_cond, access_params = get_institution_filter(
            user_inst_ids, is_admin, selected_inst_id=inst_ids or None)
        params.update(access_params)
        inst_join = ""
        inst_where = f" AND {access_cond} "

        # --- 2. EFFORT CALCULATION (denominator) ---
        # Count total recording hours for the selected institutions.
        effort_joins = " JOIN locations l ON r.location_id = l.location_id " + inst_join
        if biotope_ids:
            effort_joins += " JOIN location_biotopes lb ON l.location_id = lb.location_id "

        effort_conditions = "WHERE EXTRACT(YEAR FROM r.datetime_start) BETWEEN :start_year AND :end_year " + inst_where
        if location_ids: effort_conditions += " AND l.location_id = ANY(:location_ids) "
        if biotope_ids:   effort_conditions += " AND lb.biotope_id = ANY(:biotope_ids) "

        effort_query = text(f"""
            SELECT 
                EXTRACT(YEAR FROM r.datetime_start)::integer as year, 
                COUNT(r.recording_id) * (5.0 / 60.0) as effort_hours
            FROM recordings r 
            {effort_joins}
            {effort_conditions}
            GROUP BY year
        """)
        
        effort_result = conn.execute(effort_query, params).mappings().fetchall()
        effort_by_year = {row['year']: float(row['effort_hours']) for row in effort_result}
        total_effort = sum(effort_by_year.values())

        # --- 3. DETECTION COUNT (numerator) ---
        detections_joins = " JOIN locations l ON r.location_id = l.location_id " + inst_join
        if biotope_ids:
            detections_joins += " JOIN location_biotopes lb ON l.location_id = lb.location_id "

        # Base conditions.
        det_conditions = [
            "d.confidence >= :confidence",
            "EXTRACT(YEAR FROM r.datetime_start) BETWEEN :start_year AND :end_year",
            access_cond,
        ]
        if location_ids: det_conditions.append("l.location_id = ANY(:location_ids)")
        if biotope_ids:   det_conditions.append("lb.biotope_id = ANY(:biotope_ids)")
        
        # Species restricted to a role (bats) stay hidden from everyone else.
        if not is_admin:
            det_conditions.append("(s.required_role IS NULL OR s.required_role = ANY(:roles))")
            params['roles'] = (pam_access.role_names(current_user)
                               if current_user.is_authenticated else [])

        # Taxonomic filters.
        taxo_filters = {'class': request.args.get('class'), 'order': request.args.get('order'), 
                        'family': request.args.get('family'), 'genus': request.args.get('genus')}
        for key, value in taxo_filters.items():
            if value:
                db_col = 'order_rank' if key == 'order' else key
                det_conditions.append(f"s.{db_col} = :{key}")
                params[key] = value

        where_clause = " WHERE " + " AND ".join([c for c in det_conditions if c.strip()])

        detections_query = text(f"""
            SELECT s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en,
                   EXTRACT(YEAR FROM r.datetime_start)::integer as year, 
                   COUNT(d.detection_id) as detection_count
            FROM detections d 
            JOIN species s ON d.species_id = s.species_id 
            JOIN recordings r ON d.recording_id = r.recording_id 
            {detections_joins}
            {where_clause}
            GROUP BY s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en, year 
            ORDER BY s.scientific_name, year
        """)
        
        detections_result = conn.execute(detections_query, params).mappings().fetchall()
        
        # --- 4. PROCESSING AND NORMALISATION ---
        data_by_species = {}
        total_counts = {}

        for row in detections_result:
            if row['detection_count'] < min_detections: continue
            
            sid = row['species_id']
            year = row['year']
            
            if sid not in data_by_species:
                name = row['scientific_name']
                if lang_code == 'uk' and row['common_name_uk']: name = f"{row['common_name_uk']} ({row['scientific_name']})"
                data_by_species[sid] = {'display_name': name, 'values': {}}
                total_counts[sid] = 0
            
            # Normalise: (count / effort_hours) * 24 h.
            effort = effort_by_year.get(year, 0)
            if effort > 0:
                normalized = (row['detection_count'] / effort) * 24
                data_by_species[sid]['values'][year] = round(normalized, 2)
                total_counts[sid] += row['detection_count']

        # Build the final result list.
        all_years = list(range(start_year, end_year + 1))
        result_list = []
        for sid, data in data_by_species.items():
            # Overall index across the full period.
            data['total_normalized'] = round((total_counts[sid] / total_effort * 24), 2) if total_effort > 0 else 0
            result_list.append(data)

        result_list.sort(key=lambda x: x['display_name'])
        return jsonify({'years': all_years, 'species_data': result_list})

    except Exception as e:
        current_app.logger.error(f"Error in yearly trends table: {e}", exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500
    finally:
        if conn: conn.close()

# Every service visit with what was recorded until the next visit at that location.
# One range join instead of a query per location (the old N+1 version took seconds).
SERVICE_VISITS_SQL = text("""
    WITH v AS (
        SELECT sv.id, sv.location_id, sv.visit_datetime, sv.visit_purpose_id,
               sv.recording_hours_per_day, sv.battery_type_id, sv.sd_card_status_id,
               sv.is_operational,
               LEAD(sv.visit_datetime) OVER (PARTITION BY sv.location_id
                                             ORDER BY sv.visit_datetime) AS next_visit
        FROM service_visits sv
    )
    SELECT v.location_id, v.visit_datetime, v.visit_purpose_id, v.recording_hours_per_day,
           v.battery_type_id, v.is_operational, bt.estimated_recording_hours, scs.capacity_gb,
           MAX(r.datetime_start) AS last_recording,
           COALESCE(SUM(r.duration_minutes), 0) / 60.0 AS recorded_hours
    FROM v
    LEFT JOIN battery_types bt ON bt.id = v.battery_type_id
    LEFT JOIN sd_card_status scs ON scs.id = v.sd_card_status_id
    LEFT JOIN recordings r
           ON r.location_id = v.location_id
          AND r.datetime_start >= v.visit_datetime
          AND (v.next_visit IS NULL OR r.datetime_start < v.next_visit)
    GROUP BY v.id, v.location_id, v.visit_datetime, v.visit_purpose_id, v.recording_hours_per_day,
             v.battery_type_id, v.is_operational, bt.estimated_recording_hours, scs.capacity_gb
""")


def _service_forecast_items(conn, locations, lang_code, *, today=None, coords=None):
    """Forecast dicts for ``locations`` (rows with location_id, names, lat, lon).

    Two reads (latest recording per location, every visit with its recorded
    hours) whatever the number of locations. Shared by the manage-locations
    service mode and the service plan page.

    ``coords`` (a coord_privacy.CoordView) shifts the points of locations the
    person does not manage; the rows must then carry lat_public / lon_public.
    Without it the points are exact (the service plan lists managed ones only).
    """
    last_data_map = {
        row.location_id: row.last_data_date for row in conn.execute(text(
            "SELECT location_id, MAX(datetime_start) AS last_data_date "
            "FROM recordings GROUP BY location_id")).fetchall()
    }
    visits_by_loc = service_forecast.visits_from_rows(conn.execute(SERVICE_VISITS_SQL).fetchall())
    today = today or date.today()
    cal = service_forecast.calibrate(visits_by_loc, today)

    response_data = []
    for loc in locations:
        visits = visits_by_loc.get(loc.location_id, [])
        fc = service_forecast.forecast_location(
            loc.location_id, visits, last_data_map.get(loc.location_id), cal, today)
        name = loc.location_name
        if lang_code == 'en' and getattr(loc, 'location_name_en', None):
            name = loc.location_name_en
        if coords is None:
            lat, lon = float(loc.lat), float(loc.lon)
        else:
            lat, lon = coords.point(loc.location_id, loc.lat, loc.lon,
                                    getattr(loc, 'lat_public', None),
                                    getattr(loc, 'lon_public', None))
        response_data.append({
            'id': loc.location_id, 'name': name,
            'latitude': lat, 'longitude': lon,
            'status': fc['status'],
            'status_reason': fc['reason'],
            'last_visit_date': visits[-1].visit_datetime.strftime('%d.%m.%Y') if visits else '---',
            'days_since_visit': fc['days_since_visit'],
            'battery_days_left': fc['battery_days_left'],
            'sd_card_days_left': fc['sd_card_days_left'],
            'limiting': fc['limiting'],
            'visit_by': fc['visit_by'].strftime('%d.%m.%Y') if fc['visit_by'] else None,
            'visit_by_iso': fc['visit_by'].isoformat() if fc['visit_by'] else None,
            'lost_days': fc['lost_days'],
            'last_recording': fc['last_recording'].strftime('%d.%m.%Y') if fc['last_recording'] else None,
            'battery_source': fc['battery_source'],
            'battery_runs': fc['battery_runs'],
            'battery_capacity_hours': fc['battery_capacity_hours'],
            'hours_per_day': fc['hours_per_day'],
            'data_rate_mb_h': fc['data_rate_mb_h'],
            # Prefill for the next service record.
            'last_purpose_id': visits[-1].purpose_id if visits else None,
            'last_battery_type_id': visits[-1].battery_type_id if visits else None,
            'last_hours_per_day': visits[-1].hours_per_day if visits else None,
        })
    return response_data


DEVICE_TYPES_SQL = "SELECT id, name_ua, name_en FROM device_types ORDER BY sort_order, id"


@pam_bp.route('/<lang_code>/api/pam/locations-with-status')
@login_required
def api_get_pam_locations_with_status(lang_code):
    """PAM locations with their service forecast.

    ?institution_id=X narrows to one institution, ?location_id=X to one location
    (used by the forecast block in the location panel). The maths lives in
    service_forecast.py; calibration always uses the whole visit history, which
    exposes no per-location data.
    """
    g.lang_code = lang_code

    is_admin = current_user.has_role('admin')
    user_inst_ids = _location_page_institution_ids(current_user)
    selected_inst_id = request.args.get('institution_id', '')
    selected_loc_id = request.args.get('location_id', '')

    # Build the SQL condition for institution-based access control.
    if is_admin:
        inst_condition = "1=1"
        inst_params = {}
    elif user_inst_ids:
        inst_condition = """EXISTS (
            SELECT 1 FROM location_institutions li_perm
            WHERE li_perm.location_id = l.location_id
            AND li_perm.institution_id = ANY(:user_inst_ids)
        )"""
        inst_params = {"user_inst_ids": user_inst_ids}
    else:
        return jsonify([])

    # Additional filter for the institution selected in the dropdown.
    if selected_inst_id and selected_inst_id.isdigit():
        inst_condition += """ AND EXISTS (
            SELECT 1 FROM location_institutions li_sel
            WHERE li_sel.location_id = l.location_id
            AND li_sel.institution_id = :selected_inst_id
        )"""
        inst_params['selected_inst_id'] = int(selected_inst_id)
    if selected_loc_id and selected_loc_id.isdigit():
        inst_condition += " AND l.location_id = :selected_loc_id"
        inst_params['selected_loc_id'] = int(selected_loc_id)

    conn = None
    try:
        conn = get_pam_db_connection()

        locations = conn.execute(
            text(f"SELECT l.location_id, l.location_name, l.location_name_en, l.lat, l.lon, "
                 f"l.lat_public, l.lon_public "
                 f"FROM locations l WHERE {inst_condition}"),
            inst_params
        ).fetchall()
        if not locations:
            return jsonify([])

        return jsonify(_service_forecast_items(
            conn, locations, lang_code, coords=CoordView(conn, current_user)))
    except Exception as e:
        current_app.logger.error(f"Error fetching PAM locations with status: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load location status data'}), 500
    finally:
        if conn: conn.close()

# Equipment now on site: every visit with the names the service plan shows.
SERVICE_EQUIPMENT_SQL = text("""
    SELECT sv.location_id, sv.visit_datetime, sv.visit_purpose_id,
           sv.battery_type_id,
           CASE WHEN :lang = 'uk' THEN bt.name_ua ELSE bt.name_en END AS battery_name,
           sv.sd_card_status_id, scs.capacity_gb,
           sv.device_type_id,
           CASE WHEN :lang = 'uk' THEN dt.name_ua ELSE dt.name_en END AS device_name
    FROM service_visits sv
    LEFT JOIN battery_types bt ON bt.id = sv.battery_type_id
    LEFT JOIN sd_card_status scs ON scs.id = sv.sd_card_status_id
    LEFT JOIN device_types dt ON dt.id = sv.device_type_id
    WHERE sv.location_id = ANY(:ids)
""")


@pam_bp.route('/<lang_code>/pam/service-plan')
@login_required
@role_required('manager')
def pam_service_plan(lang_code):
    """Field view of the service plan: which recorders to visit, on a phone.

    Managers only, and only locations of institutions they manage (admins see
    all). Read-only: the service log itself stays on manage-locations. The data
    are rendered into the page so it works in one request on a weak signal.
    """
    g.lang_code = lang_code
    is_admin = current_user.has_role('admin')
    managed_ids = pam_access.manage_institution_ids(current_user)
    if is_admin:
        institutions = Institution.query.order_by(Institution.name_uk).all()
    else:
        institutions = (Institution.query.filter(Institution.id.in_(managed_ids))
                        .order_by(Institution.name_uk).all()) if managed_ids else []

    today = date.today()
    items = load_pam_service_plan(lang_code, today, managed_ids=None if is_admin else managed_ids)
    name_attr = 'name_uk' if lang_code == 'uk' else 'name_en'
    inst_list = [{'id': i.id, 'name': getattr(i, name_attr) or i.name_uk} for i in institutions]
    return render_template('pam_service_plan.html', items=items, institutions=inst_list,
                           today=today.isoformat())


def load_pam_service_plan(lang_code, today, *, managed_ids):
    """Return field rows for PAM institution IDs. Use None for an authorized admin."""
    is_admin = managed_ids is None
    items = []
    if is_admin or managed_ids:
        conn = None
        try:
            conn = get_pam_db_connection()
            where = "TRUE" if is_admin else """EXISTS (
                SELECT 1 FROM location_institutions li
                WHERE li.location_id = l.location_id AND li.institution_id = ANY(:inst_ids))"""
            locations = conn.execute(text(f"""
                SELECT l.location_id, l.location_name, l.location_name_en, l.lat, l.lon,
                       ARRAY(SELECT li2.institution_id FROM location_institutions li2
                             WHERE li2.location_id = l.location_id) AS inst_ids
                FROM locations l WHERE {where}
            """), {'inst_ids': managed_ids}).fetchall()
            if locations:
                items = _service_forecast_items(conn, locations, lang_code, today=today)
                equipment = service_forecast.current_equipment(conn.execute(
                    SERVICE_EQUIPMENT_SQL,
                    {'ids': [l.location_id for l in locations], 'lang': lang_code}).fetchall())
                inst_map = {l.location_id: list(l.inst_ids or []) for l in locations}
                fmt = lambda d: d.strftime('%d.%m.%Y') if d else None
                photo_map = (deployment_photos.latest_by_location(conn, [l.location_id for l in locations])
                             if deployment_photos.table_exists(conn) else {})
                for it in items:
                    eq = equipment.get(it['id'], {})
                    it.update(
                        module='pam',
                        key=f"pam:{it['id']}",
                        inst_ids=[i for i in inst_map.get(it['id'], []) if is_admin or i in managed_ids],
                        device=eq.get('device'),
                        battery=eq.get('battery'),
                        battery_since=fmt(eq.get('battery_since')),
                        card_gb=eq.get('card_gb'),
                        card_since=fmt(eq.get('card_since')),
                        photos=[deployment_photos.photo_json(p, lang_code, p.visit_datetime)
                                for p in photo_map.get(it['id'], [])],
                    )
        finally:
            if conn: conn.close()

    return items


@pam_bp.route('/<lang_code>/api/pam/location/<int:location_id>/service-history')
@login_required
def api_get_pam_service_history(lang_code, location_id):
    """API endpoint to fetch service history for a specific PAM location."""
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        # Access check: admin or a user whose page institutions include the
        # location (managed ones for a manager, visible ones for a verifier).
        if not current_user.has_role('admin'):
            user_inst_ids = _location_page_institution_ids(current_user)
            if not user_inst_ids:
                return jsonify({'error': 'Доступ заборонено'}), 403
            has_access = conn.execute(text("""
                SELECT 1 FROM location_institutions
                WHERE location_id = :loc_id AND institution_id = ANY(:inst_ids)
            """), {'loc_id': location_id, 'inst_ids': user_inst_ids}).fetchone()
            if not has_access:
                return jsonify({'error': 'Доступ заборонено'}), 403
        history_query = text(f"""
            SELECT
                sv.id, sv.visit_datetime, sv.is_operational, sv.comments, sv.user_id,
                sv.visit_purpose_id, sv.battery_type_id, sv.sd_card_status_id,
                sv.recording_hours_per_day, sv.device_type_id,
                CASE WHEN :lang = 'uk' THEN dt.name_ua ELSE dt.name_en END as device_info,
                CASE WHEN :lang = 'uk' THEN vp.name_ua ELSE vp.name_en END as purpose,
                CASE WHEN :lang = 'uk' THEN bt.name_ua ELSE bt.name_en END as battery_info,
                CASE WHEN :lang = 'uk' THEN scs.name_ua ELSE scs.name_en END as sd_card_info
            FROM service_visits sv
            JOIN visit_purposes vp ON sv.visit_purpose_id = vp.id
            LEFT JOIN battery_types bt ON sv.battery_type_id = bt.id
            LEFT JOIN device_types dt ON sv.device_type_id = dt.id
            JOIN sd_card_status scs ON sv.sd_card_status_id = scs.id
            WHERE sv.location_id = :location_id
            ORDER BY sv.visit_datetime DESC
            LIMIT 20
        """)
        
        visits = conn.execute(history_query, {'location_id': location_id, 'lang': lang_code}).fetchall()
        if not visits: return jsonify([])

        user_ids = [v.user_id for v in visits]
        users = User.query.filter(User.id.in_(user_ids)).all()
        user_map = {user.id: user.username for user in users}
        # Deployment photos show the exact spot: managers of the location only.
        photos_on = (deployment_photos.table_exists(conn)
                     and _user_can_edit_pam_location(conn, location_id))
        photo_map = deployment_photos.photos_by_visit(conn, [v.id for v in visits]) if photos_on else {}

        history_data = []
        for v in visits:
            history_data.append({
                'id': v.id,
                'visit_datetime': v.visit_datetime.strftime('%d.%m.%Y %H:%M'),
                'visit_datetime_raw': v.visit_datetime.strftime('%Y-%m-%dT%H:%M'),
                'user': user_map.get(v.user_id, f"User ID: {v.user_id}"),
                'is_own': v.user_id == current_user.id,
                'can_modify': v.user_id == current_user.id or current_user.has_role('admin'),
                'purpose': v.purpose,
                'visit_purpose_id': v.visit_purpose_id,
                'battery_type_id': v.battery_type_id,
                'sd_card_status_id': v.sd_card_status_id,
                'recording_hours_per_day': v.recording_hours_per_day,
                'device_type_id': v.device_type_id,
                'device_info': v.device_info,
                'is_operational': v.is_operational,
                'battery_info': v.battery_info or 'Не замінювались',
                'sd_card_info': v.sd_card_info,
                'comments': v.comments,
                'photos': [deployment_photos.photo_json(p, lang_code) for p in photo_map.get(v.id, [])],
            })
        
        return jsonify(history_data)
    except Exception as e:
        current_app.logger.error(f"Error fetching PAM service history for location {location_id}: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load history'}), 500
    finally:
        if conn: conn.close()

# A visit dated further ahead than this is a typo, not a plan (the form sends
# local time while the DB stores it as UTC, hence the slack).
SERVICE_VISIT_FUTURE_SLACK = timedelta(days=1)


class ServiceVisitInputError(ValueError):
    """Form validation failure whose message can be shown to the user."""


def _parse_service_visit(data):
    """Validate a service-log form payload; returns SQL params.

    Raises ServiceVisitInputError (user-facing message) or ValueError/TypeError
    (malformed values). A removal visit needs no battery, card or schedule: the
    recorder leaves the site. The columns are NOT NULL, so the card is stored as
    "kept" and the schedule as 0 hours (the recorder no longer records there).
    """
    visit_datetime_str = data.get('visit_datetime')
    visit_purpose_id = data.get('visit_purpose_id')
    if not visit_datetime_str or not visit_purpose_id:
        raise ServiceVisitInputError("Не всі обов'язкові поля заповнені.")
    purpose = int(visit_purpose_id)
    visit_dt = datetime.fromisoformat(visit_datetime_str)
    if visit_dt.replace(tzinfo=None) > datetime.now() + SERVICE_VISIT_FUTURE_SLACK:
        raise ServiceVisitInputError('Дата візиту в майбутньому.')

    removal = purpose == service_forecast.PURPOSE_REMOVED
    sd_card_status_id = data.get('sd_card_status_id')
    hours = data.get('recording_hours_per_day')
    if removal:
        sd_card_status_id = sd_card_status_id or service_forecast.SD_KEPT_STATUS_ID
        hours = hours or 0
    elif not sd_card_status_id or not hours:
        raise ServiceVisitInputError("Не всі обов'язкові поля заповнені.")
    hours = int(hours)
    if not (0 if removal else 1) <= hours <= 24:
        raise ServiceVisitInputError('Години запису мають бути від 1 до 24.')

    # The recorder model belongs to a deployment: asked at installation only.
    device = data.get('device_type_id') if purpose == service_forecast.PURPOSE_INSTALL else None
    if purpose == service_forecast.PURPOSE_INSTALL and not device:
        raise ServiceVisitInputError('Вкажіть тип приладу.')

    is_operational_str = data.get('is_camera_operational')
    battery = data.get('battery_type_id')
    return {
        'device_type_id': int(device) if device else None,
        'visit_datetime': visit_dt,
        'visit_purpose_id': purpose,
        'battery_type_id': int(battery) if battery and not removal else None,
        'sd_card_status_id': int(sd_card_status_id),
        'recording_hours_per_day': hours,
        'is_operational': True if is_operational_str == 'true' else False if is_operational_str == 'false' else None,
        'comments': (data.get('comments') or '').strip() or None,
    }


def _location_page_institution_ids(user):
    """Institutions whose recorders ``user`` sees on manage-locations.

    A holder of the ``manager`` role sees only the institutions they manage
    (since 2026-11-13: a manager must not see recorders of parks they only
    verify for). A plain verifier keeps the read-only view of what they can
    see. Admins are handled by the callers (they see everything).
    """
    if user.has_role('manager'):
        return pam_access.manage_institution_ids(user)
    return pam_access.allowed_institution_ids(user)


def _user_can_edit_pam_location(conn, location_id):
    """Admin, or a user who manages an institution linked to the location
    (seeing the location is not enough since 2026-10-27)."""
    if current_user.has_role('admin'):
        return True
    user_inst_ids = pam_access.manage_institution_ids(current_user)
    if not user_inst_ids:
        return False
    return conn.execute(text("""
        SELECT 1 FROM location_institutions
        WHERE location_id = :loc_id AND institution_id = ANY(:inst_ids)
    """), {'loc_id': location_id, 'inst_ids': user_inst_ids}).fetchone() is not None


@pam_bp.route('/<lang_code>/api/pam/service-log/create', methods=['POST'])
@login_required
@role_required('manager')
def api_create_pam_service_visit(lang_code):
    """API endpoint to create a new entry in the PAM service log."""
    g.lang_code = lang_code
    conn = None
    try:
        data = request.json or {}
        location_id = data.get('location_id')
        if not location_id:
            return jsonify({'success': False, 'error': "Не всі обов'язкові поля заповнені."}), 400
        try:
            params = _parse_service_visit(data)
        except ServiceVisitInputError as e:
            return jsonify({'success': False, 'error': str(e)}), 400
        params.update(location_id=int(location_id), user_id=current_user.id)

        conn = get_pam_db_connection()
        if not _user_can_edit_pam_location(conn, int(location_id)):
            return jsonify({'success': False, 'error': 'Доступ заборонено'}), 403
        new_id = conn.execute(text("""
            INSERT INTO service_visits (location_id, user_id, visit_datetime, is_operational,
                                        battery_type_id, sd_card_status_id, recording_hours_per_day,
                                        visit_purpose_id, comments, device_type_id)
            VALUES (:location_id, :user_id, :visit_datetime, :is_operational,
                    :battery_type_id, :sd_card_status_id, :recording_hours_per_day,
                    :visit_purpose_id, :comments, :device_type_id)
            RETURNING id
        """), params).fetchone()
        conn.commit()
        new_id = new_id[0] if new_id else None

        current_app.logger.info(f"User {current_user.username} created new PAM service visit for location {location_id}")
        return jsonify({'success': True, 'message': 'Запис успішно додано до журналу!',
                        'visit_id': new_id}), 201
    except (ValueError, TypeError) as e:
        if conn: conn.rollback()
        current_app.logger.warning(f"Invalid data for PAM service visit creation: {e}")
        return jsonify({'success': False, 'error': 'Передано некоректні дані.'}), 400
    except Exception as e:
        if conn: conn.rollback()
        current_app.logger.error(f"Error creating PAM service visit: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Помилка сервера при збереженні запису.'}), 500
    finally:
        if conn: conn.close()


def _check_visit_editable(conn, visit_id):
    """None if the current user may change this visit, else an error response.

    Location access is required; besides that, only the author or an admin may
    change or delete a record, so one manager cannot rewrite another's log.
    """
    row = conn.execute(
        text("SELECT location_id, user_id FROM service_visits WHERE id = :id"), {'id': visit_id}
    ).fetchone()
    if not row:
        return jsonify({'success': False, 'error': 'Запис не знайдено.'}), 404
    if not _user_can_edit_pam_location(conn, row.location_id):
        return jsonify({'success': False, 'error': 'Доступ заборонено'}), 403
    if not current_user.has_role('admin') and row.user_id != current_user.id:
        return jsonify({'success': False, 'error': 'Змінювати можна лише власні записи.'}), 403
    return None


@pam_bp.route('/<lang_code>/api/pam/service-visit/<int:visit_id>/update', methods=['POST'])
@login_required
@role_required('manager')
def api_update_pam_service_visit(lang_code, visit_id):
    """API endpoint to update an existing entry in the PAM service log."""
    g.lang_code = lang_code
    conn = None
    try:
        try:
            params = _parse_service_visit(request.json or {})
        except ServiceVisitInputError as e:
            return jsonify({'success': False, 'error': str(e)}), 400
        params['id'] = visit_id

        conn = get_pam_db_connection()
        error = _check_visit_editable(conn, visit_id)
        if error:
            return error
        conn.execute(text("""
            UPDATE service_visits
            SET visit_datetime          = :visit_datetime,
                visit_purpose_id        = :visit_purpose_id,
                battery_type_id         = :battery_type_id,
                sd_card_status_id       = :sd_card_status_id,
                recording_hours_per_day = :recording_hours_per_day,
                is_operational          = :is_operational,
                comments                = :comments,
                -- Only installations send a model; editing any other visit
                -- keeps the one already stored (e.g. a backfilled first visit).
                device_type_id          = COALESCE(:device_type_id, device_type_id)
            WHERE id = :id
        """), params)
        conn.commit()

        current_app.logger.info(f"User {current_user.username} updated PAM service visit {visit_id}")
        return jsonify({'success': True, 'message': 'Запис оновлено.'})
    except (ValueError, TypeError) as e:
        if conn: conn.rollback()
        current_app.logger.warning(f"Invalid data for PAM service visit update: {e}")
        return jsonify({'success': False, 'error': 'Некоректні дані.'}), 400
    except Exception as e:
        if conn: conn.rollback()
        current_app.logger.error(f"Error updating PAM service visit {visit_id}: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Помилка сервера.'}), 500
    finally:
        if conn: conn.close()


@pam_bp.route('/<lang_code>/api/pam/service-visit/<int:visit_id>/delete', methods=['POST'])
@login_required
@role_required('manager')
def api_delete_pam_service_visit(lang_code, visit_id):
    """Delete a mistaken entry from the PAM service log (author or admin)."""
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        error = _check_visit_editable(conn, visit_id)
        if error:
            return error
        deleted = conn.execute(text("DELETE FROM service_visits WHERE id = :id RETURNING location_id"),
                               {'id': visit_id}).fetchone()
        conn.commit()
        # Photo rows went with the visit (ON DELETE CASCADE); the files follow.
        if deleted:
            deployment_photos.remove_files(deployment_photos.photos_root(), deleted[0], visit_id)
        current_app.logger.info(f"User {current_user.username} deleted PAM service visit {visit_id}")
        return jsonify({'success': True, 'message': 'Запис видалено.'})
    except Exception as e:
        if conn: conn.rollback()
        current_app.logger.error(f"Error deleting PAM service visit {visit_id}: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Помилка сервера.'}), 500
    finally:
        if conn: conn.close()


# ─── Deployment photos of a service visit ────────────────────────────────
# See deployment_photos.py. Adding and removing: the author of the visit or an
# admin (as editing the visit). Viewing: managers of the location and admins.

def _photos_unavailable():
    return jsonify({'success': False,
                    'error': 'Фото візитів ще не ввімкнено на сервері.'}), 503


@pam_bp.route('/<lang_code>/api/pam/service-visit/<int:visit_id>/photos', methods=['POST'])
@login_required
@role_required('manager')
def api_upload_pam_visit_photo(lang_code, visit_id):
    """Attach one photo (multipart field ``photo``) to a service visit."""
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        if not deployment_photos.table_exists(conn):
            return _photos_unavailable()
        error = _check_visit_editable(conn, visit_id)
        if error:
            return error
        upload = request.files.get('photo')
        if not upload:
            return jsonify({'success': False, 'error': 'Файл не передано.'}), 400
        data = upload.read(deployment_photos.MAX_UPLOAD_BYTES + 1)
        loc_id = conn.execute(text("SELECT location_id FROM service_visits WHERE id = :id"),
                              {'id': visit_id}).scalar()
        photo = deployment_photos.add_photo(
            conn, visit_id=visit_id, location_id=loc_id, user_id=current_user.id,
            data=data, original_name=upload.filename, root=deployment_photos.photos_root())
        conn.commit()
        current_app.logger.info("User %s added deployment photo %s to PAM visit %s",
                                current_user.username, photo['id'], visit_id)
        row = deployment_photos.get_photo(conn, photo['id'])
        return jsonify({'success': True, 'photo': deployment_photos.photo_json(row, lang_code)}), 201
    except deployment_photos.PhotoError as e:
        if conn: conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        if conn: conn.rollback()
        current_app.logger.error(f"Error uploading photo for PAM visit {visit_id}: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Помилка сервера.'}), 500
    finally:
        if conn: conn.close()


@pam_bp.route('/<lang_code>/api/pam/service-visit-photo/<int:photo_id>/delete', methods=['POST'])
@login_required
@role_required('manager')
def api_delete_pam_visit_photo(lang_code, photo_id):
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        if not deployment_photos.table_exists(conn):
            return _photos_unavailable()
        row = deployment_photos.get_photo(conn, photo_id)
        if not row:
            return jsonify({'success': False, 'error': 'Фото не знайдено.'}), 404
        error = _check_visit_editable(conn, row.visit_id)
        if error:
            return error
        deployment_photos.delete_photo_row(conn, photo_id)
        conn.commit()
        deployment_photos.remove_files(deployment_photos.photos_root(), row.location_id,
                                       row.visit_id, row.file_key)
        current_app.logger.info("User %s deleted deployment photo %s", current_user.username, photo_id)
        return jsonify({'success': True})
    except Exception as e:
        if conn: conn.rollback()
        current_app.logger.error(f"Error deleting PAM visit photo {photo_id}: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Помилка сервера.'}), 500
    finally:
        if conn: conn.close()


@pam_bp.route('/<lang_code>/pam/service-visit-photo/<int:photo_id>/<any(thumb, full):size>')
@login_required
def pam_visit_photo_file(lang_code, photo_id, size):
    """Serve a deployment photo to a manager of its location (or an admin)."""
    conn = None
    try:
        conn = get_pam_db_connection()
        if not deployment_photos.table_exists(conn):
            abort(404)
        row = deployment_photos.get_photo(conn, photo_id)
        if not row or not _user_can_edit_pam_location(conn, row.location_id):
            abort(404)
        path = deployment_photos.file_path(deployment_photos.photos_root(), row.location_id,
                                           row.visit_id, row.file_key, size)
    finally:
        if conn: conn.close()
    if not os.path.isfile(path):
        abort(404)
    response = send_file(path, mimetype='image/jpeg', max_age=7 * 24 * 3600)
    response.cache_control.private = True
    response.cache_control.public = False
    return response


@pam_bp.route('/<lang_code>/api/pam/get-weather-overlay')
def api_get_weather_overlay(lang_code):
    """
    API endpoint to fetch weather overlay data.
    Coordinates are determined dynamically:
    1. Centroid of actual detections (if filter results exist).
    2. Centroid of selected locations (if no detections).
    3. Default centre (fallback).
    """
    from .utils import get_weather_data, get_pam_db_connection
    
    try:
        # 1. Collect parameters.
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        species_name = request.args.get('species')
        institution_id = _dashboard_institution_filter()
        location_ids_str = request.args.get('locations', '')
        biotope_ids_str = request.args.get('biotopes', '')
        
        try:
            confidence = float(request.args.get('confidence', 0.95))
        except (ValueError, TypeError):
            confidence = 0.95

        if not start_date or not end_date:
            return jsonify({'error': 'Dates required'}), 400
            
        # 2. Default coordinates.
        target_lat = 49.94
        target_lon = 23.70
        
        conn = None
        try:
            conn = get_pam_db_connection()

            user_inst_ids = pam_access.allowed_institution_ids(current_user)
            is_admin = current_user.is_authenticated and current_user.has_role('admin')
            inst_condition, inst_params = get_institution_filter(user_inst_ids, is_admin, selected_inst_id=institution_id)

            # 3. Attempt 1: find the centroid of actual detections.
            conditions = [
                "s.scientific_name = :species",
                "d.confidence >= :confidence",
                "DATE(r.datetime_start) BETWEEN :start_date AND :end_date",
                inst_condition
            ]
            
            params = {
                'species': species_name,
                'confidence': confidence,
                'start_date': start_date,
                'end_date': end_date,
                **inst_params,
            }
            
            joins = """
                JOIN recordings r ON d.recording_id = r.recording_id
                JOIN locations l ON r.location_id = l.location_id
                JOIN species s ON d.species_id = s.species_id
            """
            
            if location_ids_str:
                loc_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()]
                if loc_ids:
                    conditions.append("l.location_id = ANY(:loc_ids)")
                    params['loc_ids'] = loc_ids
            
            if biotope_ids_str:
                bio_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()]
                if bio_ids:
                    joins += " JOIN location_biotopes lb ON l.location_id = lb.location_id"
                    conditions.append("lb.biotope_id = ANY(:bio_ids)")
                    params['bio_ids'] = bio_ids
            
            where_clause = " AND ".join(conditions)
            
            centroid_sql = text(f"""
                SELECT AVG(l.lat), AVG(l.lon)
                FROM detections d
                {joins}
                WHERE {where_clause}
            """)
            
            res = conn.execute(centroid_sql, params).fetchone()
            
            if res and res[0] is not None and res[1] is not None:
                target_lat = float(res[0])
                target_lon = float(res[1])
                current_app.logger.info(f"Weather: Using centroid of DETECTIONS: {target_lat}, {target_lon}")
            
            # 4. Attempt 2: if no detections, use the centroid of selected locations.
            elif location_ids_str:
                # Re-parse IDs as they may have been consumed above.
                loc_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()]
                if loc_ids:
                    res_loc = conn.execute(text(
                        f"SELECT AVG(l.lat), AVG(l.lon) FROM locations l "
                        f"WHERE l.location_id = ANY(:ids) AND {inst_condition}"
                    ), {'ids': loc_ids, **inst_params}).fetchone()
                    
                    if res_loc and res_loc[0]:
                        target_lat = float(res_loc[0])
                        target_lon = float(res_loc[1])
                        current_app.logger.info(f"Weather: Using centroid of SELECTED LOCATIONS: {target_lat}, {target_lon}")
            else:
                current_app.logger.info(f"Weather: Using DEFAULT coordinates: {target_lat}, {target_lon}")

        except Exception as db_err:
            current_app.logger.error(f"Error calculating weather centroid: {db_err}")
        finally:
            if conn: conn.close()
        
        # 5. Fetch weather data (from DB cache or Open-Meteo API).
        weather_data = get_weather_data(start_date, end_date, target_lat, target_lon)
        
        # 6. Format the response.
        result = {
            'dates': [],
            'temp_mean': [],
            'temp_min': [],
            'temp_max': [],
            'precipitation': [],
            'wind_speed_max': [],
            'wind_speed_mean': [],
            'humidity': [],
            'pressure': [],
            'debug_coords': {'lat': target_lat, 'lon': target_lon}
        }
        
        for row in weather_data:
            result['dates'].append(row['date'])
            
            # Temperature.
            result['temp_mean'].append(row.get('temperature_2m_mean'))
            result['temp_min'].append(row.get('temperature_2m_min'))
            result['temp_max'].append(row.get('temperature_2m_max'))
            
            # Precipitation.
            result['precipitation'].append(row.get('precipitation_sum', 0))
            
            # Wind speed (max and mean).
            result['wind_speed_max'].append(row.get('wind_speed_10m_max'))
            result['wind_speed_mean'].append(row.get('wind_speed_10m_mean'))
            
            # Other.
            result['humidity'].append(row.get('relative_humidity_2m_mean'))
            result['pressure'].append(row.get('surface_pressure_mean'))
            
        return jsonify(result)
        
    except Exception as e:
        current_app.logger.error(f"API Weather Error: {e}", exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500
    
@pam_bp.route('/<lang_code>/api/pam/export-detailed-data')
@login_required
def export_detailed_data(lang_code):
    """Export dashboard data to a single Excel file with 4 sheets.

    Needs PAM export rights, as the data export page (2026-12-14).
    """
    if not has_pam_export_access():
        abort(403)
    try:
        # 1. Collect parameters (identical to chart endpoints).
        species_name = request.args.get('species')
        start_date = request.args.get('start_date')
        end_date = request.args.get('end_date')
        institution_id = _dashboard_institution_filter()
        location_ids_str = request.args.get('locations', '')
        biotope_ids_str = request.args.get('biotopes', '')
        location_ids = [int(id) for id in location_ids_str.split(',') if id.isdigit()] or None
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()] or None
        
        try:
            confidence = float(request.args.get('confidence', 0.75))
            min_detections = int(request.args.get('min_detections', 1))
        except (ValueError, TypeError):
            confidence = 0.75
            min_detections = 1

        if not species_name:
            return jsonify({'error': 'Species name is required'}), 400

        from .utils import (
            get_unique_detection_points, 
            get_daily_detection_counts, 
            get_weather_data,
            get_time_scatter_data,
            get_filtered_detections,
            get_pam_db_connection
        )

        # Sheet 1: Map Locations.
        map_points = get_unique_detection_points(
            lang_code=lang_code, species_name=species_name, start_date=start_date, end_date=end_date,
            confidence=confidence, location_ids=location_ids, biotope_ids=biotope_ids, min_detections=min_detections,
            institution_id=institution_id
        )
        
        # Sheet 2: Daily Dynamics & Weather.
        daily_data = get_daily_detection_counts(
            species_name=species_name, start_date=start_date, end_date=end_date,
            confidence=confidence, location_ids=location_ids, biotope_ids=biotope_ids, excel_exp=True,
            institution_id=institution_id
        )
        
        # For weather coordinates, use centroid of map_points or the default.
        target_lat, target_lon = 49.94, 23.70
        if map_points:
            lats = [p['lat'] for p in map_points]
            lons = [p['lon'] for p in map_points]
            target_lat = sum(lats) / len(lats)
            target_lon = sum(lons) / len(lons)
            
        weather_data = get_weather_data(start_date, end_date, target_lat, target_lon)

        # Sheet 3: Time Activity & Sun.
        time_scatter = get_time_scatter_data(
            species_name=species_name, start_date=start_date, end_date=end_date,
            confidence=confidence, location_ids=location_ids, biotope_ids=biotope_ids, excel_exp=True,
            institution_id=institution_id
        )

        # Sheet 4: Raw Detections — reuse get_time_scatter_data since it already contains
        # verification_result and time, covering all points shown in the chart.
        

        # 1. Map DataFrame.
        df_map = pd.DataFrame(map_points)
        if not df_map.empty:
            df_map['verification_status'] = df_map['is_verified'].apply(lambda x: 'Verified' if x else 'Unverified')
            # Rename and select output columns.
            df_map = df_map[['location_id', 'location_name', 'lat', 'lon', 'detection_count', 'verification_status']]
        
        # 2. Daily + Weather DataFrame.
        df_daily = pd.DataFrame({'date': daily_data['dates'], 'detections_count': daily_data['counts']})
        df_weather = pd.DataFrame(weather_data)
        
        if not df_daily.empty and not df_weather.empty:
            # Merge on date.
            df_combined = pd.merge(df_daily, df_weather, on='date', how='left')
        else:
            df_combined = df_daily

        # 3. TIME ACTIVITY + SUN
        detections_list = time_scatter.get('detections', [])
        sun_times_list = time_scatter.get('sun_times', [])
        
        df_time = pd.DataFrame(detections_list)
        df_sun = pd.DataFrame(sun_times_list)
        
        if not df_time.empty:
            # Map verification status codes to labels.
            def get_status_label(val):
                if val == 1: return 'Confirmed'
                if val == 0: return 'Rejected'
                return 'Automatic'
            
            df_time['verification_status'] = df_time['verification_result'].apply(get_status_label)
            
            # Join sunrise/sunset data to each detection record by date.
            if not df_sun.empty:
                df_time = pd.merge(df_time, df_sun[['date', 'sunrise', 'sunset']], on='date', how='left')
            
            # Select output columns.
            df_time = df_time[['date', 'time', 'confidence', 'verification_status', 'sunrise', 'sunset']]

        # --- WRITE TO EXCEL ---
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            # Sheet 1
            df_map.to_excel(writer, sheet_name='Map_Locations', index=False)
            
            # Sheet 2
            df_combined.to_excel(writer, sheet_name='Daily_Dynamics_Weather', index=False)
            
            # Sheet 3
            df_time.to_excel(writer, sheet_name='Raw_Data', index=False)
            
            
        output.seek(0)
        
        filename = f"PAM_Export_{species_name}_{start_date}_{end_date}.xlsx"
        
        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename
        )

    except Exception as e:
        current_app.logger.error(f"Export Error: {e}", exc_info=True)
        return jsonify({'error': 'Server error during export'}), 500

@pam_bp.route('/<lang_code>/pam/evaluation/species/<int:species_id>')
@login_required
def species_evaluation_detail(lang_code, species_id):
    """Render the regression analysis page for a single species + model."""
    g.lang_code = lang_code

    selected_model_id, _is_ref = _resolve_model_choice(request.args.get('model_id', type=int))
    data = get_species_logistic_data(species_id, model_id=selected_model_id)

    if not data:
        flash('Дані для цього виду відсутні або ще не розраховані.', 'warning')
        return redirect(url_for('pam.evaluation_results', lang_code=lang_code))

    # Build a user-friendly display name for the page title.
    info = data['info']
    display_name = info['scientific_name']
    if lang_code == 'uk' and info['common_name_uk']:
        display_name = f"{info['common_name_uk']} ({info['scientific_name']})"
    elif lang_code == 'en' and info['common_name_en']:
        display_name = f"{info['common_name_en']} ({info['scientific_name']})"

    return render_template(
        'pam_evaluation_species_detail.html',
        data=data,
        display_name=display_name,
        species_id=species_id,
        selected_model_id=selected_model_id,
        can_export=has_pam_export_access(),
    )

@pam_bp.route('/<lang_code>/pam/evaluation/export-species/<int:species_id>')
@login_required
def download_species_evaluation_excel(lang_code, species_id):
    """Export logistic regression data to Excel (PAM export rights, 2026-12-14)."""
    if not has_pam_export_access():
        abort(403)
    try:
        selected_model_id, _is_ref = _resolve_model_choice(request.args.get('model_id', type=int))
        data = get_species_logistic_data(species_id, model_id=selected_model_id)
        if not data:
            return "No data", 404

        # 1. Data Points sheet.
        df_points = pd.DataFrame(data['points'])
        df_points = df_points.rename(columns={
            'confidence': 'Confidence Score (X)',
            'outcome': 'Binary Outcome (Y)',
            'avg_verification': 'Raw Consensus Score'
        })

        # 2. Model Parameters sheet.
        # Filter the info dict to keep model parameters only.
        info = data['info']
        metrics = {k: v for k, v in info.items() if k not in ['scientific_name', 'common_name_uk', 'common_name_en']}
        df_params = pd.DataFrame([metrics])
        
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            df_points.to_excel(writer, sheet_name='Data Points', index=False)
            df_params.to_excel(writer, sheet_name='Model Parameters', index=False)
            
            # Insert the logistic regression formula.
            ws = writer.sheets['Model Parameters']
            ws.cell(row=5, column=1, value="Formula: P(x) = 1 / (1 + exp(-(beta0 + beta1 * x)))")

        output.seek(0)
        filename = f"Regression_{info['scientific_name']}.xlsx"
        
        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename
        )

    except Exception as e:
        current_app.logger.error(f"Export error: {e}")
        return "Export failed", 500


# ---------------------------------------------------------------------------
# PAM IMPORT
# ---------------------------------------------------------------------------

# Scores below 0.25 were removed from pam_db on 2026-12-25; only an admin may add such again.
# The floor limits the threshold a person picks. The thresholds of the species may be lower (some
# frogs have 0.1): only an admin sets them, so an import by species is not clamped.
IMPORT_DEFAULT_CONFIDENCE = 0.25


def _import_min_confidence():
    return 0.1 if current_user.has_role('admin') else 0.25


@pam_bp.route('/<lang_code>/pam/import')
@login_required
@role_required('manager')
def pam_import(lang_code):
    """Import page: select location, classifier, upload BirdNET CSV files."""
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        is_admin = current_user.has_role('admin')

        if is_admin:
            all_inst_objects = Institution.query.order_by(Institution.name_uk).all()
        else:
            all_inst_objects = pam_access.manage_institutions(current_user)

        if lang_code == 'uk':
            inst_names_map = {i.id: i.name_uk for i in all_inst_objects}
        else:
            inst_names_map = {i.id: (i.name_en or i.name_uk) for i in all_inst_objects}

        institutions = [{'id': i.id, 'name': inst_names_map[i.id]} for i in all_inst_objects]

        raw_rows = conn.execute(text("""
            SELECT l.location_id, l.location_name, l.location_name_en, l.lat, l.lon, li.institution_id
            FROM locations l
            LEFT JOIN location_institutions li ON l.location_id = li.location_id
            ORDER BY l.location_name
        """)).fetchall()

        locations_dict = {}
        for row in raw_rows:
            lid = row.location_id
            if lid not in locations_dict:
                loc_name = row.location_name
                if lang_code == 'en' and row.location_name_en:
                    loc_name = row.location_name_en
                locations_dict[lid] = {
                    'location_id': lid,
                    'name': loc_name,
                    'latitude': float(row.lat),
                    'longitude': float(row.lon),
                    'inst_ids': [],
                }
            if row.institution_id:
                locations_dict[lid]['inst_ids'].append(row.institution_id)

        user_inst_ids = pam_access.manage_institution_ids(current_user)
        if is_admin:
            final_locations = list(locations_dict.values())
        else:
            final_locations = [
                loc for loc in locations_dict.values()
                if any(i in user_inst_ids for i in loc['inst_ids'])
            ]

        importers_list = [{'key': imp.key, 'name': imp.name} for imp in IMPORTERS.values()]

        biotopes_result = conn.execute(text(
            "SELECT id, name_ua, name_en FROM biotopes ORDER BY name_ua"
        )).fetchall()
        biotopes = [dict(row._mapping) for row in biotopes_result]

        # Classifier models (for the "Model" dropdown). The display label is
        # "<name> <version>" (version omitted when blank).
        #
        # Only models with a conf_column are offered: one without it has nowhere
        # to store its scores (migration 0006), so selecting it could only ever
        # end in the 400 the POST route returns. This mirrors get_models_list();
        # the query is inline because this route already holds a connection.
        model_rows = conn.execute(text(
            "SELECT model_id, name, version, conf_column FROM models "
            "WHERE conf_column IS NOT NULL ORDER BY model_id"
        )).fetchall()
        models = [
            {'model_id': r.model_id,
             'label': (f"{r.name} {r.version}".strip() if r.version else r.name),
             'species_thresholds': has_species_thresholds(r.conf_column)}
            for r in model_rows
        ]

        return render_template(
            'pam_import.html',
            institutions=institutions,
            locations_data=final_locations,
            importers=importers_list,
            models=models,
            classifiers=classifier_versions.list_classifiers(conn),
            min_confidence=_import_min_confidence(),
            default_confidence=IMPORT_DEFAULT_CONFIDENCE,
            biotopes=biotopes,
            geoserver_url=current_app.config.get('GEOSERVER_URL', ''),
        )
    except Exception as e:
        current_app.logger.error(f"PAM import page error: {e}", exc_info=True)
        flash('Помилка завантаження сторінки імпорту.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))
    finally:
        if conn:
            conn.close()


@pam_bp.route('/<lang_code>/api/pam/import', methods=['POST'])
@login_required
@role_required('manager')
def api_pam_import(lang_code):
    """
    Process a batch of uploaded detection files for a given location.

    Form fields:
        location_id  – integer
        format       – parser key ('birdnet' = BirdNET CSV, 'raven' = Raven
                       Selection Table). Falls back to legacy 'classifier'.
        model_id     – integer, references the models table (which classifier
                       model produced these detections)
        threshold_mode – 'species' (default): each detection is compared with the
                       audio_min_confidence of its species; 'single': with
                       confidence_threshold
        confidence_threshold – only for 'single': 0.25 to 1, for admins 0.1 to 1 (default 0.25); detections below
                       it are dropped before insertion (NULL confidence kept)
        files        – one or more file uploads
    """
    g.lang_code = lang_code
    try:
        location_id = request.form.get('location_id', type=int)
        if not location_id:
            return jsonify({'success': False, 'error': 'location_id is required'}), 400

        # 'format' is the new field; 'classifier' kept for backward compatibility.
        fmt = request.form.get('format') or request.form.get('classifier', 'birdnet')
        importer = IMPORTERS.get(fmt)
        if not importer:
            return jsonify({'success': False, 'error': f'Unknown format: {fmt}'}), 400

        model_id = request.form.get('model_id', type=int)

        files = request.files.getlist('files')
        if not files:
            return jsonify({'success': False, 'error': 'No files uploaded'}), 400

        # File duration (min) — same for the whole batch; default 5.
        duration_minutes = request.form.get('duration_minutes', 5, type=float)
        if not duration_minutes or duration_minutes <= 0:
            duration_minutes = 5

        is_admin = current_user.has_role('admin')

        threshold_mode = request.form.get('threshold_mode') or THRESHOLD_SPECIES
        if threshold_mode not in THRESHOLD_MODES:
            return jsonify({'success': False, 'error': 'Unknown threshold_mode'}), 400

        # Detections below it are dropped before insertion. The floor is enforced here,
        # not only by the slider.
        confidence_threshold = request.form.get('confidence_threshold', type=float)
        if confidence_threshold is None:
            confidence_threshold = IMPORT_DEFAULT_CONFIDENCE
        confidence_threshold = min(max(confidence_threshold, _import_min_confidence()), 1.0)

        # Resolve the model's score column and — for non-admins — verify
        # location access. Only models with a conf_column are importable: a
        # model without one has nowhere to store confidences (migration 0006),
        # and get_models_list() already keeps those out of the form, so this is
        # the guard for a hand-crafted request.
        conn = get_pam_db_connection()
        try:
            model_rows = conn.execute(text(
                "SELECT model_id, conf_column FROM models WHERE conf_column IS NOT NULL"
            )).fetchall()
            conf_columns = {r.model_id: r.conf_column for r in model_rows}
            if model_id is None or model_id not in conf_columns:
                return jsonify({
                    'success': False,
                    'error': 'Invalid model_id, or this model cannot store confidences'
                }), 400
            conf_column = conf_columns[model_id]
            if threshold_mode == THRESHOLD_SPECIES and not has_species_thresholds(conf_column):
                return jsonify({'success': False, 'error': str(_(
                    'Пороги видів підібрані для оцінок BirdNET і не підходять цій моделі. '
                    'Виберіть режим «Один поріг для всіх».'))}), 400

            # Release behind BirdNET files that do not name it themselves.
            classifier = classifier_versions.IMPORT_DEFAULT
            classifier_id = request.form.get('classifier_id', type=int)
            if classifier_id is not None:
                found = conn.execute(text(
                    'SELECT name, model_version, analyzer_version FROM classifiers WHERE classifier_id = :c'),
                    {'c': classifier_id}).fetchone()
                if not found:
                    return jsonify({'success': False, 'error': 'Unknown classifier_id'}), 400
                classifier = tuple(found)

            if not is_admin:
                user_inst_ids = pam_access.manage_institution_ids(current_user)
                row = conn.execute(text("""
                    SELECT 1 FROM location_institutions
                    WHERE location_id = :loc AND institution_id = ANY(:insts)
                    LIMIT 1
                """), {'loc': location_id, 'insts': user_inst_ids}).fetchone()
                if not row:
                    return jsonify({'success': False, 'error': 'Access denied to this location'}), 403
        finally:
            conn.close()

        engine = get_pam_engine()
        processor = PAMImportProcessor(engine, location_id, importer,
                                       duration_minutes=duration_minutes,
                                       model_id=model_id,
                                       conf_column=conf_column,
                                       confidence_threshold=confidence_threshold,
                                       classifier=classifier,
                                       threshold_mode=threshold_mode)
        stats = processor.process_batch(files)

        current_app.logger.info(
            f"PAM import: user={current_user.id}, location={location_id}, "
            f"format={fmt}, model_id={model_id}, "
            f"threshold_mode={threshold_mode}, "
            f"conf_threshold={confidence_threshold if threshold_mode != THRESHOLD_SPECIES else None}, "
            f"stats={stats}"
        )
        return jsonify({'success': True, 'stats': stats})

    except ValueError as e:
        # Intentional user-facing validation messages from pam_import_utils.
        current_app.logger.error(f"PAM import validation error: {e}")
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"PAM import API error: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Internal server error'}), 500


# ──────────────────────────────────────────────────────────────────────────────
# AUTOMATED SAMPLE UPLOAD — confidence-stratified segment sampling.
# Parallel to /pam/verification/upload (ZIP). The server draws a stratified
# detection sample; the browser cuts the windows from the operator's LOCAL
# recordings and streams them back; each is FLAC-encoded and registered with an
# explicit detection_id/recording_id link. See pam_segment_sampling.py.
# ──────────────────────────────────────────────────────────────────────────────

def _pam_upload_dir():
    """Resolve (and create) the PAM segment upload directory. Shared helper."""
    upload_dir = current_app.config.get('PAM_UPLOAD_PATH')
    if not upload_dir:
        upload_dir = os.path.join(current_app.instance_path, 'uploads', 'pam_segments')
        current_app.logger.warning(
            f"PAM_UPLOAD_PATH not configured, using fallback: {upload_dir}")
    os.makedirs(upload_dir, exist_ok=True)
    return upload_dir


def _pam_manager_required(view):
    """Allow admins and managers with a PAM institution to manage."""
    from functools import wraps

    @wraps(view)
    @login_required
    @role_required('manager')
    def wrapped(*args, **kwargs):
        if not pam_access.manages_any(current_user):
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def _sample_managed_location_ids(conn, location_ids=None):
    """Keep locations linked to an institution the user manages in PAM."""
    if current_user.has_role('admin'):
        return list(location_ids)
    user_inst_ids = pam_access.manage_institution_ids(current_user)
    if not user_inst_ids:
        return []
    rows = conn.execute(text("""
        SELECT DISTINCT location_id FROM location_institutions
        WHERE institution_id = ANY(:insts)
          AND (:all_locations OR location_id = ANY(:locs))
    """), {'locs': location_ids or [], 'all_locations': location_ids is None,
           'insts': user_inst_ids}).fetchall()
    return [r.location_id for r in rows]


#: Species per sample or local export: one sampling query each.
MAX_EXPORT_SPECIES = 20


def _sample_species_allowed(conn, scientific_name, *, species_id=None):
    if pam_access.is_admin(current_user):
        return True
    return conn.execute(text("""
        SELECT 1 FROM species
        WHERE (lower(scientific_name) = lower(:name) OR species_id = :species_id)
          AND (required_role IS NULL OR required_role = ANY(:roles))
    """), {'name': scientific_name, 'species_id': species_id,
           'roles': pam_access.role_names(current_user)}
    ).fetchone() is not None


@pam_bp.route('/<lang_code>/pam/verification/sample-upload')
@_pam_manager_required
def sample_upload(lang_code):
    """Automated sample-upload page: cascade + local folder + client-side cut."""
    g.lang_code = lang_code
    conn = None
    try:
        conn = get_pam_db_connection()
        is_admin = pam_access.is_admin(current_user)
        managed_ids = pam_access.manage_institution_ids(current_user)
        raw_rows = conn.execute(text("""
            SELECT l.location_id, l.location_name, l.location_name_en, l.ecoregion_code,
                   li.institution_id
            FROM locations l
            LEFT JOIN location_institutions li ON l.location_id = li.location_id
            WHERE (:is_admin OR li.institution_id = ANY(:managed_ids))
              AND EXISTS (
                SELECT 1 FROM recordings r
                WHERE r.location_id = l.location_id
                  AND EXISTS (SELECT 1 FROM detections d WHERE d.recording_id = r.recording_id)
            )
            ORDER BY l.location_name
        """), {'is_admin': is_admin, 'managed_ids': managed_ids}).fetchall()

        locations_dict = {}
        institution_ids = set()
        for row in raw_rows:
            lid = row.location_id
            if lid not in locations_dict:
                loc_name = row.location_name
                if lang_code == 'en' and row.location_name_en:
                    loc_name = row.location_name_en
                locations_dict[lid] = {'location_id': lid, 'name': loc_name, 'inst_ids': [],
                                       'ecoregion': row.ecoregion_code}
            if row.institution_id:
                locations_dict[lid]['inst_ids'].append(row.institution_id)
                institution_ids.add(row.institution_id)

        institution_objects = Institution.query.filter(Institution.id.in_(institution_ids)) \
            .order_by(Institution.name_uk).all()
        institutions = [
            {'id': inst.id, 'name': (inst.name_en or inst.name_uk) if lang_code == 'en' else inst.name_uk}
            for inst in institution_objects
        ]

        models = get_models_list()
        reference_id = get_reference_model_id(conn)
        current_year = datetime.now().year
        earliest_year = current_year
        if is_admin:
            earliest_year = get_earliest_recording_year(conn)
        elif locations_dict:
            earliest = conn.execute(text("""
                SELECT MIN(datetime_start) FROM recordings WHERE location_id = ANY(:ids)
            """), {'ids': list(locations_dict)}).scalar()
            if earliest:
                earliest_year = max(EARLIEST_YEAR_FLOOR, min(earliest.year, current_year))
        return render_template(
            'pam_sample_upload.html',
            institutions=institutions,
            # Region buttons filter the location list by the location's own
            # region (since 2026-12-16), only regions that have a listed location.
            ecoregions=[e for e in all_ecoregions(conn, lang_code)
                        if any(loc['ecoregion'] == e['id'] for loc in locations_dict.values())],
            locations_data=list(locations_dict.values()),
            clip_shifts=SAMPLE_CLIP_SHIFTS,
            default_clip=DEFAULT_SAMPLE_CLIP,
            models=models,
            reference_model_id=reference_id,
            earliest_year=earliest_year,
            current_year=current_year,
            year_options=list(range(earliest_year, current_year + 1)),
            can_verify=current_user.has_role('pam_verifier'),
            max_export_species=MAX_EXPORT_SPECIES,
        )
    except Exception as e:
        current_app.logger.error(f"PAM sample-upload page error: {e}", exc_info=True)
        flash('Помилка завантаження сторінки.', 'danger')
        return redirect(url_for('pam.pam_home', lang_code=lang_code))
    finally:
        if conn:
            conn.close()


@pam_bp.route('/<lang_code>/api/pam/sample/species')
@_pam_manager_required
def api_sample_species(lang_code):
    """Species that have detections at the given locations (cascade step)."""
    conn = None
    try:
        raw = request.args.get('location_ids', '')
        location_ids = [int(x) for x in raw.split(',') if x.strip().isdigit()]
        catalog = request.args.get('catalog') == '1' and not location_ids
        if not location_ids and not catalog:
            return jsonify({'species': []})

        conn = get_pam_db_connection()
        if not catalog:
            location_ids = _sample_managed_location_ids(conn, location_ids)
            if not location_ids:
                return jsonify({'species': []})

        source = "FROM species s WHERE EXISTS (SELECT 1 FROM detections d WHERE d.species_id = s.species_id)"
        if not catalog:
            source = """
                FROM detections d
                JOIN recordings r ON d.recording_id = r.recording_id
                JOIN species s ON d.species_id = s.species_id
                WHERE r.location_id = ANY(:locs)
            """
        rows = conn.execute(text(f"""
            SELECT DISTINCT s.species_id, s.scientific_name,
                   s.common_name_uk, s.common_name_en, s.class AS class_name,
                   s.order_rank AS order_name, s.family AS family_name, s.genus AS genus_name
            {source}
              AND (:is_admin OR s.required_role IS NULL OR s.required_role = ANY(:roles))
            ORDER BY s.scientific_name
        """), {
            'locs': location_ids, 'is_admin': pam_access.is_admin(current_user),
            'roles': pam_access.role_names(current_user),
        }).mappings().fetchall()

        species = []
        for row in rows:
            display = row['scientific_name']
            if lang_code == 'uk' and row['common_name_uk']:
                display = f"{row['common_name_uk']} ({row['scientific_name']})"
            elif lang_code == 'en' and row['common_name_en']:
                display = f"{row['common_name_en']} ({row['scientific_name']})"
            species.append({
                'species_id': row['species_id'],
                'scientific_name': row['scientific_name'],
                'text': display,
                'class_name': row.get('class_name') or '',
                'order_name': row.get('order_name') or '',
                'family_name': row.get('family_name') or '',
                'genus_name': row.get('genus_name') or '',
            })
        return jsonify({'species': species})
    except Exception as e:
        current_app.logger.error(f"api_sample_species error: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load species'}), 500
    finally:
        if conn:
            conn.close()



# ──────────────────────────────────────────────────────────────────────────────
# TARGETED SEGMENT CUTTING for one time window (opened from the co-occurrence map)
#
# The stratified sampler answers "give me a representative set". This answers
# "cut exactly the detections behind this point in this window". Same browser
# machinery, same upload endpoint, different way of choosing the plan — see
# pam_segment_sampling.plan_window_segments.
#
# Deliberately NOT in the PAM hub: it is only ever reached from a map popup,
# and on its own it would be a page with no way to fill it in.
# ──────────────────────────────────────────────────────────────────────────────

@pam_bp.route('/<lang_code>/pam/verification/segment-window')
@_pam_manager_required
def segment_window(lang_code):
    """One-screen cutter for the detections of a single time window."""
    from .pam_segment_sampling import ALLOWED_SEGMENT_DURATIONS

    g.lang_code = lang_code
    return render_template(
        'pam_segment_window.html',
        segment_durations=ALLOWED_SEGMENT_DURATIONS,
        models=get_models_list(),
        reference_model_id=get_reference_model_id(),
        atlas_scope='recording_from' in request.args,
    )


@pam_bp.route('/<lang_code>/api/pam/sample/plan-window', methods=['POST'])
@_pam_manager_required
def api_sample_plan_window(lang_code):
    """The cutting plan for every not-yet-cut detection inside one window.

    With ``windows`` (``LOC@FROM/TO;...``, see ``_parse_windows_arg``) the plan
    is the union over all listed windows, each cut at its own location, capped
    at ``MAX_LIST_SEGMENTS``; without it the single-window behaviour is unchanged.
    """
    from .pam_segment_sampling import (plan_window_segments, MAX_WINDOW_SEGMENTS,
                                       MAX_LIST_SEGMENTS)
    from .recording_scope import RecordingScope

    conn = None
    try:
        payload = request.get_json(silent=True) or {}
        species_name = (payload.get('species_name') or '').strip()
        try:
            windows = _parse_windows_arg(payload.get('windows'))
        except ValueError as exc:
            return jsonify({'success': False, 'error': str(exc)}), 400
        location_ids = [int(x) for x in (payload.get('location_ids') or [])
                        if str(x).strip().lstrip('-').isdigit()]
        if windows:
            location_ids = sorted({w[0] for w in windows})
        if not species_name or not location_ids:
            return jsonify({'success': False,
                            'error': 'species_name and location_ids are required'}), 400
        try:
            recording_scope = RecordingScope.from_params(payload)
        except ValueError as exc:
            return jsonify({'success': False, 'error': str(exc)}), 400
        try:
            from_ts = _parse_ts_arg(payload.get('from_ts'))
            to_ts = _parse_ts_arg(payload.get('to_ts'))
        except ValueError:
            return jsonify({'success': False, 'error': 'Invalid from_ts/to_ts'}), 400
        if not windows and recording_scope is None and (
                from_ts is None or to_ts is None or to_ts <= from_ts):
            return jsonify({'success': False,
                            'error': 'from_ts must be before to_ts'}), 400

        conf_thr = _optional_float(payload.get('confidence_threshold'))
        conf_thr = 0.0 if conf_thr is None else min(max(conf_thr, 0.0), 1.0)

        conn = get_pam_db_connection()

        allowed = _sample_managed_location_ids(conn, location_ids)
        if not allowed or not _sample_species_allowed(conn, species_name):
            return jsonify({'success': False, 'error': 'Access denied'}), 403

        # Model, and the column holding its score (migration 0006) -- the same
        # two steps the stratified sampler takes, so both pages tag segments
        # for the same model and read the same confidence.
        requested_model_id = payload.get('model_id')
        try:
            requested_model_id = (int(requested_model_id)
                                  if requested_model_id is not None else None)
        except (TypeError, ValueError):
            requested_model_id = None
        model_id, _is_reference = _resolve_model_choice(requested_model_id)
        from .utils import get_model_conf_columns
        conf_column = get_model_conf_columns(conn).get(model_id, 'confidence')
        if windows:
            allowed_set, seen, segments = set(allowed), set(), []
            for loc, w_from, w_to in windows:
                if loc not in allowed_set or len(segments) >= MAX_LIST_SEGMENTS:
                    continue
                for seg in plan_window_segments(
                        species_name=species_name, location_ids=[loc],
                        from_ts=w_from, to_ts=w_to, confidence_threshold=conf_thr,
                        conn=conn, model_id=model_id, conf_column=conf_column,
                        max_rows=MAX_LIST_SEGMENTS - len(segments)):
                    if seg['detection_id'] not in seen:
                        seen.add(seg['detection_id'])
                        segments.append(seg)
            return jsonify({'success': True, 'count': len(segments),
                            'model_id': model_id, 'limit': MAX_LIST_SEGMENTS,
                            'windows': len(windows), 'segments': segments})
        segments = plan_window_segments(
            species_name=species_name,
            location_ids=allowed,
            from_ts=from_ts,
            to_ts=to_ts,
            confidence_threshold=conf_thr,
            conn=conn,
            model_id=model_id,
            conf_column=conf_column,
            recording_scope=recording_scope,
        )
        return jsonify({'success': True, 'count': len(segments),
                        'model_id': model_id, 'limit': MAX_WINDOW_SEGMENTS,
                        'segments': segments})
    except Exception as e:
        current_app.logger.error(f"api_sample_plan_window error: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Internal server error'}), 500
    finally:
        if conn:
            conn.close()

# Extensions the browser cutter treats as one recording in different containers.
RECORDING_AUDIO_EXTS = ('.wav', '.flac', '.mp3')


@pam_bp.route('/<lang_code>/api/pam/sample/recording-locations', methods=['POST'])
@_pam_manager_required
def api_sample_recording_locations(lang_code):
    """Resolve local basenames to an unambiguous PAM location in bounded batches."""
    body = request.get_json(silent=True)
    names = body.get('filenames') if isinstance(body, dict) else None
    if not isinstance(names, list) or not 1 <= len(names) <= 1000 or any(
            not isinstance(name, str) or not 1 <= len(name) <= 255
            or any(char in name for char in ('/', '\\', '\x00')) for name in names):
        return jsonify({'error': 'Invalid filenames'}), 400

    # The local archive may hold a recording as .flac while pam_db lists it
    # as .wav (or the other way round), so each name is looked up in every
    # spelling and answered under the name the browser sent. Matching stays
    # on exact `filename` values so the index on it is still used.
    by_stem = defaultdict(set)
    spellings = set()
    for name in set(names):
        stem, ext = os.path.splitext(name)
        if ext.lower() in RECORDING_AUDIO_EXTS:
            by_stem[stem.lower()].add(name)
            spellings.update(stem + e for e in ('.wav', '.WAV', '.flac', '.FLAC'))
        else:
            by_stem[name.lower()].add(name)
        spellings.add(name)

    conn = get_pam_db_connection()
    try:
        admin = pam_access.is_admin(current_user)
        managed = [] if admin else _sample_managed_location_ids(conn)
        rows = conn.execute(text("""
            WITH candidates AS (
                SELECT filename, location_id FROM recordings WHERE filename = ANY(:names)
                UNION ALL
                SELECT legacy.filename, r.location_id
                FROM recordings r
                CROSS JOIN LATERAL (
                    SELECT regexp_replace(replace(r.filename, chr(92), '/'), '^.*/', '') AS filename
                ) legacy
                WHERE (strpos(r.filename, '/') > 0 OR strpos(r.filename, chr(92)) > 0)
                  AND legacy.filename = ANY(:names)
            ), stems AS (
                SELECT lower(regexp_replace(filename, '\\.(wav|flac|mp3)$', '', 'i')) AS stem,
                       location_id
                FROM candidates
            ), matches AS (
                SELECT stem, min(location_id) AS location_id
                FROM stems
                GROUP BY stem
                HAVING count(DISTINCT location_id) = 1
            )
            SELECT m.stem, l.location_id, l.lat, l.lon
            FROM matches m JOIN locations l ON l.location_id = m.location_id
            WHERE (:admin OR l.location_id = ANY(:managed))
        """), {'names': sorted(spellings), 'admin': admin, 'managed': managed}).mappings()
        locations = {}
        for row in rows:
            found = {
                'location_id': row['location_id'],
                'lat': float(row['lat']) if row['lat'] is not None else None,
                'lon': float(row['lon']) if row['lon'] is not None else None,
            }
            for name in by_stem.get(row['stem'], ()):
                locations[name] = found
        return jsonify({'locations': locations})
    finally:
        conn.close()


@pam_bp.route('/<lang_code>/api/pam/sample/prepare', methods=['POST'])
@_pam_manager_required
def api_sample_prepare(lang_code):
    """Draw a confidence-stratified detection sample for a species + locations.

    JSON body: species_name or species_names[] (several species, ``sample_size``
    is then the limit per species), location_ids[], confidence_threshold,
    confidence_max, n_strata, sample_size, month_start, month_end, year_start,
    year_end. Returns the list of detections to cut client-side.

    The season/year window is a month range plus a year range rather than two
    dates: an operator sampling, say, the spring chorus wants every February to
    April on record, not one contiguous span. See run_stratified_sample.

    ``destination: "local"`` asks for an export plan instead: the browser
    copies or cuts into a local folder and nothing reaches the server. It
    takes ``verification`` / ``verdict`` (VERIFICATION_FILTERS / VERDICT_FILTERS)
    and ``unit`` (``segments`` or ``files``). Detections already cut are
    included, because an export is about what the archive holds. Without
    ``destination`` and ``species_names`` the request and the answer are
    exactly the historical server-upload ones.
    """
    from .pam_segment_sampling import VERDICT_FILTERS, VERIFICATION_FILTERS

    conn = None
    try:
        data = request.get_json(silent=True) or {}
        local_export = data.get('destination') == 'local'
        species_name = (data.get('species_name') or '').strip()
        location_ids = [int(x) for x in (data.get('location_ids') or []) if str(x).isdigit()]
        species_names = [species_name] if species_name else []
        raw_names = data.get('species_names')
        if raw_names is not None:
            if not isinstance(raw_names, list) or any(not isinstance(n, str) for n in raw_names):
                return jsonify({'success': False, 'error': 'species_names must be a list'}), 400
            species_names = list(dict.fromkeys(n.strip() for n in raw_names if n.strip()))
        if len(species_names) > MAX_EXPORT_SPECIES:
            return jsonify({'success': False,
                            'error': f'at most {MAX_EXPORT_SPECIES} species'}), 400
        if local_export:
            verification = data.get('verification') or 'any'
            verdict = data.get('verdict') or 'any'
            unit = data.get('unit') or 'segments'
            if (verification not in VERIFICATION_FILTERS or verdict not in VERDICT_FILTERS
                    or unit not in ('segments', 'files')):
                return jsonify({'success': False,
                                'error': 'invalid verification, verdict or unit'}), 400
        if not species_names or not location_ids:
            return jsonify({'success': False, 'error': 'species_name and location_ids required'}), 400

        conf_thr = min(max(float(data.get('confidence_threshold', 0.1) or 0.1), 0.0), 1.0)
        n_strata = min(max(int(data.get('n_strata', 10) or 10), 1), 50)
        sample_size = int(data.get('sample_size', 700) or 700)

        # Upper confidence bound. 1.0 is the whole range, so it is dropped
        # rather than turned into a redundant `<= 1.0` clause.
        conf_max = _optional_float(data.get('confidence_max'))
        if conf_max is not None:
            conf_max = min(max(conf_max, 0.0), 1.0)
            if conf_max >= 1.0:
                conf_max = None
        if conf_max is not None and conf_max < conf_thr:
            return jsonify({'success': False,
                            'error': 'confidence_max must be >= confidence_threshold'}), 400

        month_start = _optional_int(data.get('month_start'))
        month_end = _optional_int(data.get('month_end'))
        if (month_start is None) != (month_end is None):
            return jsonify({'success': False,
                            'error': 'month_start and month_end must be given together'}), 400
        for m in (month_start, month_end):
            if m is not None and not 1 <= m <= 12:
                return jsonify({'success': False,
                                'error': 'month bounds must be 1..12'}), 400

        year_start = _optional_int(data.get('year_start'))
        year_end = _optional_int(data.get('year_end'))
        if (year_start is None) != (year_end is None):
            return jsonify({'success': False,
                            'error': 'year_start and year_end must be given together'}), 400
        if year_start is not None and year_start > year_end:
            return jsonify({'success': False,
                            'error': 'year_start must not be later than year_end'}), 400

        # Exact calendar period, sent when the page was opened from the species
        # dashboard (pam_detailed). Inclusive days, same as the dashboard.
        try:
            date_from = _optional_date(data.get('date_from'))
            date_to = _optional_date(data.get('date_to'))
        except ValueError:
            return jsonify({'success': False,
                            'error': 'date_from/date_to must be YYYY-MM-DD'}), 400
        if (date_from is None) != (date_to is None):
            return jsonify({'success': False,
                            'error': 'date_from and date_to must be given together'}), 400
        if date_from is not None and date_from > date_to:
            return jsonify({'success': False,
                            'error': 'date_from must not be later than date_to'}), 400

        conn = get_pam_db_connection()
        location_ids = _sample_managed_location_ids(conn, location_ids)
        if not location_ids:
            return jsonify({'success': False, 'error': 'Access denied to these locations'}), 403
        for name in species_names:
            if not _sample_species_allowed(conn, name):
                return jsonify({'success': False, 'error': 'Access denied to this species'}), 403

        # Resolve which model to sample for (default: BirdNET 2.4 reference, so
        # behaviour is unchanged when the client sends no model_id).
        requested_model_id = data.get('model_id')
        try:
            requested_model_id = int(requested_model_id) if requested_model_id is not None else None
        except (TypeError, ValueError):
            requested_model_id = None
        model_id, _is_reference = _resolve_model_choice(requested_model_id)

        # The column holding this model's score (migration 0006). _resolve_model_choice
        # only returns models present in get_models_list(), i.e. ones that have a
        # column, so the fallback below is belt-and-braces.
        from .utils import get_model_conf_columns
        conf_column = get_model_conf_columns(conn).get(model_id, 'confidence')

        extra = {}
        if local_export:
            extra = {'skip_sampled': False, 'verification': verification,
                     'verdict': verdict, 'per_recording': unit == 'files'}
        elif len(species_names) > 1:
            extra = {'part_counter': defaultdict(int)}
        segments, per_species = [], []
        for name in species_names:
            plan = run_stratified_sample(
                name, location_ids,
                confidence_threshold=conf_thr, n_strata=n_strata,
                sample_size=sample_size, conn=conn,
                model_id=model_id, conf_column=conf_column,
                confidence_max=conf_max,
                month_start=month_start, month_end=month_end,
                year_start=year_start, year_end=year_end,
                date_from=date_from, date_to=date_to, **extra,
            )
            for item in plan:
                item['species_name'] = name
            segments.extend(plan)
            per_species.append({'species_name': name, 'count': len(plan)})
        answer = {'success': True, 'count': len(segments),
                  'model_id': model_id, 'segments': segments}
        if local_export or raw_names is not None:
            answer['per_species'] = per_species
        if local_export:
            answer.update(destination='local', unit=unit)
        return jsonify(answer)
    except Exception as e:
        current_app.logger.error(f"api_sample_prepare error: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Failed to prepare sample'}), 500
    finally:
        if conn:
            conn.close()


@pam_bp.route('/<lang_code>/api/pam/sample/prepare-gaps', methods=['POST'])
@_pam_manager_required
def api_sample_prepare_gaps(lang_code):
    """Plan new clips across the archive within managed locations and optional filters."""
    from .pam_gap_sampling import plan_gap_sample
    from .utils import get_model_conf_columns

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'Invalid sample parameters'}), 400
    species_name = data.get('species_name', '')
    species_names = data.get('species_names', [species_name] if species_name else [])
    location_ids = data.get('location_ids', [])
    institution_id = data.get('institution_id')
    institution_ids = data.get('institution_ids', [institution_id] if institution_id is not None else [])
    sample_size = data.get('sample_size', 700)
    model_id = data.get('model_id')
    taxonomy = {key: data.get(key, '') for key in (
        'class_name', 'order_name', 'family_name', 'genus_name',
    )}
    if (not isinstance(species_names, list) or len(species_names) > MAX_EXPORT_SPECIES
            or any(not isinstance(name, str) for name in species_names)
            or not isinstance(location_ids, list)
            or any(not isinstance(value, str) for value in taxonomy.values())
            or any(type(value) is not int or not 0 < value < 2**31 for value in location_ids)
            or not isinstance(institution_ids, list)
            or any(type(value) is not int or not 0 < value < 2**31 for value in institution_ids)
            or (institution_id is not None and
                (type(institution_id) is not int or institution_id not in institution_ids))
            or type(sample_size) is not int or not 1 <= sample_size <= MAX_SAMPLE_PER_SPECIES
            or (model_id is not None and type(model_id) is not int)):
        return jsonify({'success': False, 'error': 'Invalid sample parameters'}), 400

    is_admin = pam_access.is_admin(current_user)
    managed_ids = pam_access.manage_institution_ids(current_user)
    if not is_admin and (not managed_ids or not set(institution_ids).issubset(managed_ids)):
        return jsonify({'success': False, 'error': 'Access denied to this institution'}), 403

    species_names = list(dict.fromkeys(name.strip() for name in species_names if name.strip()))
    access_sql, access_params = _segment_access_sql('seg')
    params = {
        **access_params,
        **{key: value.strip() for key, value in taxonomy.items()},
        'is_admin': is_admin,
        'managed_ids': managed_ids,
        'roles': pam_access.role_names(current_user),
        'all_species': not species_names,
        'species_names': species_names,
        'all_institutions': not institution_ids,
        'institution_ids': sorted(set(institution_ids)),
        'all_locations': not location_ids,
        'location_ids': location_ids,
    }
    try:
        model_id, _ = _resolve_model_choice(model_id)
        with get_pam_db_connection() as conn:
            if not all(_sample_species_allowed(conn, name) for name in species_names):
                return jsonify({'success': False, 'error': 'Access denied to this species'}), 403
            conf_column = get_model_conf_columns(conn).get(model_id, 'confidence')
            segments, search_limited = plan_gap_sample(
                conn, access_sql=access_sql, params=params,
                sample_size=sample_size, model_id=model_id, conf_column=conf_column,
            )
        return jsonify({'success': True, 'count': len(segments), 'model_id': model_id,
                        'segments': segments, 'search_limited': search_limited})
    except Exception as e:
        current_app.logger.error(f"api_sample_prepare_gaps error: {e}", exc_info=True)
        return jsonify({'success': False, 'error': _('Не вдалося підібрати сегменти для прогалин.')}), 500


def _validate_managed_sample_upload(conn, meta):
    """Bind manager uploads to the source detection and its managed location."""
    from .utils import get_model_conf_columns

    conf_column = get_model_conf_columns(conn).get(meta['model_id'], 'confidence')
    source = conn.execute(text(f"""
        SELECT r.location_id, r.filename, r.datetime_start, l.location_name,
               s.scientific_name, d.start_s, d.{conf_column} AS confidence
        FROM detections d
        JOIN recordings r ON r.recording_id = d.recording_id
        JOIN locations l ON l.location_id = r.location_id
        JOIN species s ON s.species_id = d.species_id
        WHERE d.detection_id = :detection_id AND d.recording_id = :recording_id
          AND d.species_id = :species_id
          AND (s.required_role IS NULL OR s.required_role = ANY(:roles))
    """), {
        'detection_id': meta['detection_id'], 'recording_id': meta['recording_id'],
        'species_id': meta['species_id'], 'roles': pam_access.role_names(current_user),
    }).fetchone()
    if source is None or not _user_can_edit_pam_location(conn, source.location_id):
        return 'Access denied to this detection', 403

    part = re.search(r'_part([1-9][0-9]{0,8})\.flac\Z', meta['segment_filename'])
    if part is None or source.confidence is None:
        return 'Invalid segment filename or model', 400
    filename = build_segment_filename(
        source.confidence, source.filename, source.start_s, int(part[1]),
        location_name=source.location_name, datetime_start=source.datetime_start,
    )
    if meta['segment_filename'] != filename:
        return 'Invalid segment filename', 400

    recorded_at = source.datetime_start
    meta.update(
        species_name=source.scientific_name,
        confidence=source.confidence,
        location_name=_location_token(source.filename, source.location_name),
        recorded_date=recorded_at.date() if recorded_at else None,
        recorded_time=recorded_at.time() if recorded_at else None,
    )
    return None


@pam_bp.route('/<lang_code>/api/pam/sample/upload-segment', methods=['POST'])
@_pam_manager_required
def api_sample_upload_segment(lang_code):
    """Receive one client-cut WAV clip + metadata; FLAC-encode and register it.

    Multipart form:
        segment            – the WAV clip (file)
        species_name, species_id, detection_id, recording_id,
        segment_filename, confidence, location_name,
        recorded_date, recorded_time  – metadata (form fields)
    """
    conn = None
    try:
        clip = request.files.get('segment')
        if clip is None or clip.filename == '':
            return jsonify({'success': False, 'error': 'No segment file'}), 400

        def _int(name):
            v = request.form.get(name, type=int)
            return v
        meta = {
            'species_name': request.form.get('species_name', ''),
            'species_id': _int('species_id'),
            'detection_id': _int('detection_id'),
            'recording_id': _int('recording_id'),
            'segment_filename': request.form.get('segment_filename', ''),
            'confidence': request.form.get('confidence', type=float),
            'location_name': request.form.get('location_name', ''),
            'recorded_date': request.form.get('recorded_date') or None,
            'recorded_time': request.form.get('recorded_time') or None,
            # Which model this segment was sampled for; fall back to the
            # reference model if the client omits it (behaviour-preserving).
            'model_id': _resolve_model_choice(_int('model_id'))[0],
            # How the plan chose it. Missing (a page opened before the deploy)
            # stays unknown and out of the accuracy metrics.
            'selection_method': clean_method(request.form.get('selection_method')),
            'window_start_s': clean_window_start(request.form.get('window_start_s')),
        }
        if not meta['species_id'] or not meta['detection_id'] or not meta['segment_filename']:
            return jsonify({'success': False, 'error': 'Missing required metadata'}), 400

        is_admin = pam_access.is_admin(current_user)
        conn = get_pam_db_connection()
        if not is_admin:
            with conn.begin():
                error = _validate_managed_sample_upload(conn, meta)
            if error:
                message, status_code = error
                return jsonify({'success': False, 'error': message}), status_code

        wav_bytes = clip.read()
        if not wav_bytes:
            return jsonify({'success': False, 'error': 'Empty segment'}), 400

        status, seg_id = save_and_register_segment(
            wav_bytes, meta, _pam_upload_dir(), conn, isolate_file=not is_admin,
        )

        if status == 'saved':
            return jsonify({'success': True, 'status': 'saved', 'segment_id': seg_id})
        if status == 'duplicate':
            return jsonify({'success': True, 'status': 'duplicate'})
        return jsonify({'success': False, 'status': 'error',
                        'error': 'Failed to save segment'}), 500
    except Exception as e:
        current_app.logger.error(f"api_sample_upload_segment error: {e}", exc_info=True)
        return jsonify({'success': False, 'error': 'Internal server error'}), 500
    finally:
        if conn:
            conn.close()


# ──────────────────────────────────────────────────────────────────────────────
# SIMULTANEOUS DETECTIONS (co-occurrence): a lower bound on calling individuals
#
# Every endpoint computes on request: opening the page
# runs nothing but the cheap filter lists, exactly like the other PAM analytics
# pages. See app/pam/cooccurrence.py for what the numbers mean.
# ──────────────────────────────────────────────────────────────────────────────

def _cooc_access(selected_inst_ids=None):
    """Limit location queries to institutions the manager manages in PAM."""
    if pam_access.is_admin(current_user):
        return get_institution_filter(is_admin=True, selected_inst_id=selected_inst_ids)
    managed_ids = set(pam_access.manage_institution_ids(current_user))
    if isinstance(selected_inst_ids, ScopeSelection):
        # A region pick: managed locations, narrowed to the selection.
        if not managed_ids:
            return 'FALSE', {}
        cond, params = get_institution_filter(is_admin=True, selected_inst_id=sorted(managed_ids))
        sel_sql, sel_params = selection_condition(selected_inst_ids, prefix='cooc_sel')
        if sel_sql:
            cond += f" AND {sel_sql}"
            params.update(sel_params)
        return cond, params
    selected_inst_ids = split_selection(selected_inst_ids)[0]
    if selected_inst_ids:
        managed_ids.intersection_update(selected_inst_ids)
    if not managed_ids:
        return 'FALSE', {}
    return get_institution_filter(is_admin=True, selected_inst_id=sorted(managed_ids))


def _cooc_ecoregions(conn, lang_code):
    """Regions with a location the manager may analyse: ``[{'id', 'text'}]``.

    Since 2026-12-16 the region is a column of the location (ecoregions.py),
    so a region lists the locations standing in it, whoever owns them.
    """
    cond, params = _cooc_access()
    return ecoregions_of_locations(conn, lang_code, cond, params)


def _cooc_institution_ids(p):
    """The scope to filter on: the explicit institution picks plus the regions.

    Union, not intersection: picking an ecoregion and an institution outside it
    means "both", which is what the two controls read as. Returns a plain id
    list without regions, a ScopeSelection with them.
    """
    if p['ecoregions']:
        return ScopeSelection(tuple(p['institution_ids']), tuple(p['ecoregions']))
    return sorted(set(p['institution_ids']))


def _cooc_season(raw):
    """One season boundary as MM*100+DD, or None when the field is blank."""
    from .cooccurrence import mmdd
    if raw in (None, ''):
        return None
    return mmdd(raw)


def _cooc_params(src):
    """Validate and clamp one request's parameters.

    ``src`` is request.json or request.args. Raises CooccurrenceError with a
    message meant for the user; the caller turns that into a 400.
    """
    from .cooccurrence import (
        CooccurrenceError, CONF_COLUMNS, CLUSTER_METHODS,
        DEFAULT_WINDOW_S, DEFAULT_MIN_CONF, DEFAULT_MIN_DISTANCE_M,
        DEFAULT_CLUSTER_METHOD, DEFAULT_SWEEP_MIN_S, DEFAULT_SWEEP_MAX_S,
        DEFAULT_SWEEP_STEP_S, WINDOW_MIN_S, WINDOW_MAX_S,
    )

    def _ids(key):
        raw = src.get(key)
        if isinstance(raw, (list, tuple)):
            return [int(x) for x in raw if str(x).strip().lstrip('-').isdigit()]
        return _parse_id_list(raw)

    def _strings(key):
        raw = src.get(key)
        if isinstance(raw, (list, tuple)):
            return [str(x) for x in raw if str(x).strip()]
        return [x for x in (str(raw or '').split(',')) if x.strip()]

    def _date(key):
        raw = (src.get(key) or '').strip()
        if not raw:
            raise CooccurrenceError('Не задано період.')
        try:
            return datetime.strptime(raw[:10], '%Y-%m-%d').replace(tzinfo=timezone.utc)
        except ValueError:
            raise CooccurrenceError(f'Не розпізнано дату: {raw}')

    conf_column = src.get('conf_column') or 'confidence'
    if conf_column not in CONF_COLUMNS:
        raise CooccurrenceError(f'Невідома колонка confidence: {conf_column}')
    cluster_method = src.get('cluster_method') or DEFAULT_CLUSTER_METHOD
    if cluster_method not in CLUSTER_METHODS:
        raise CooccurrenceError(f'Невідомий метод розведення: {cluster_method}')

    min_conf = _optional_float(src.get('min_conf'))
    if min_conf is None:
        min_conf = DEFAULT_MIN_CONF
    min_conf = min(max(min_conf, 0.0), 1.0)

    min_distance = _optional_float(src.get('min_distance_m'))
    if min_distance is None:
        min_distance = DEFAULT_MIN_DISTANCE_M
    min_distance = min(max(min_distance, 0.0), 50000.0)

    window_s = _optional_int(src.get('window_s')) or DEFAULT_WINDOW_S
    window_s = min(max(window_s, WINDOW_MIN_S), WINDOW_MAX_S)
    step_s = _optional_int(src.get('step_s')) or window_s

    # `end` is exclusive; the UI shows an inclusive last day, so add one.
    end = _date('end') + timedelta(days=1)

    return {
        'species': src.get('species'),
        'start': _date('start'),
        'end': end,
        'window_s': window_s,
        'step_s': min(max(step_s, 1), window_s),
        'min_distance_m': min_distance,
        'cluster_method': cluster_method,
        'min_conf': min_conf,
        'conf_column': conf_column,
        'min_locations': min(max(_optional_int(src.get('min_locations')) or 1, 1), 100),
        # A season window pools the same calendar stretch across every year, so
        # only (month, day) survives; the year the picker sends is discarded.
        'season_from': _cooc_season(src.get('season_from')),
        'season_to': _cooc_season(src.get('season_to')),
        'institution_ids': _ids('institution_ids'),
        'ecoregions': _strings('ecoregions'),
        'biotope_ids': _ids('biotope_ids'),
        'location_ids': _ids('location_ids'),
        'sweep_min_s': _optional_int(src.get('sweep_min_s')) or DEFAULT_SWEEP_MIN_S,
        'sweep_max_s': _optional_int(src.get('sweep_max_s')) or DEFAULT_SWEEP_MAX_S,
        'sweep_step_s': _optional_int(src.get('sweep_step_s')) or DEFAULT_SWEEP_STEP_S,
    }


@pam_bp.route('/<lang_code>/pam/cooccurrence')
@_pam_manager_required
def pam_cooccurrence(lang_code):
    """Render the simultaneous-detections page. Computes nothing on load."""
    from .utils import get_available_species
    from . import cooccurrence as cooc

    g.lang_code = lang_code
    try:
        species_list = get_available_species(lang_code)
    except Exception as e:
        current_app.logger.error(f"pam_cooccurrence: species list failed: {e}")
        species_list = []

    period_start, period_end = None, None
    ecoregions = []
    conn = None
    try:
        conn = get_pam_db_connection()
        cond, params = _cooc_access()
        period_start, period_end = cooc.period_bounds(conn, cond, params)
        ecoregions = _cooc_ecoregions(conn, lang_code)
    except Exception as e:
        current_app.logger.warning(f"pam_cooccurrence: period bounds failed: {e}")
    finally:
        if conn:
            conn.close()

    # Default period: the last 12 months of the record, not of the calendar.
    default_end = period_end or date.today().isoformat()
    try:
        de = datetime.strptime(default_end, '%Y-%m-%d').date()
        default_start = (de - relativedelta(months=12)).isoformat()
        if period_start and default_start < period_start:
            default_start = period_start
    except ValueError:
        default_start = period_start or default_end

    return render_template(
        'pam_cooccurrence.html',
        available_species=species_list,
        models=get_models_list(),
        geoserver_url=current_app.config.get('GEOSERVER_URL', ''),
        ecoregions=ecoregions,
        season_decades=cooc.season_decades(),
        # Which popup action each visitor gets. Verification is open to any
        # verifier; the cutting links use the same managed location scope.
        can_verify=current_user.is_authenticated and current_user.has_role('pam_verifier'),
        can_sample=pam_access.manages_any(current_user),
        period_start=period_start,
        period_end=period_end,
        default_start=default_start,
        default_end=default_end,
        window_min_s=cooc.WINDOW_MIN_S,
        window_max_s=cooc.WINDOW_MAX_S,
        cluster_methods=cooc.CLUSTER_METHODS,
        defaults={
            'window_s': cooc.DEFAULT_WINDOW_S,
            'min_distance_m': cooc.DEFAULT_MIN_DISTANCE_M,
            'min_conf': cooc.DEFAULT_MIN_CONF,
            'cluster_method': cooc.DEFAULT_CLUSTER_METHOD,
            'sweep_min_s': cooc.DEFAULT_SWEEP_MIN_S,
            'sweep_max_s': cooc.DEFAULT_SWEEP_MAX_S,
            'sweep_step_s': cooc.DEFAULT_SWEEP_STEP_S,
        },
    )


@pam_bp.route('/<lang_code>/api/pam/cooccurrence/filters')
@_pam_manager_required
def api_cooccurrence_filters(lang_code):
    return _pam_filters_data(lang_code, managed=True)


def _cooc_species_allowed(conn, token):
    token = str(token).strip() if token is not None else ''
    if not token:
        return True  # The analysis reports the missing species as a validation error.
    if token.isdigit():
        return _sample_species_allowed(conn, None, species_id=int(token))
    return _sample_species_allowed(conn, token)


@pam_bp.route('/<lang_code>/api/pam/cooccurrence/run', methods=['POST'])
@_pam_manager_required
def api_cooccurrence_run(lang_code):
    """Window table + spacing rule + histogram + per-window map detail."""
    from . import cooccurrence as cooc

    conn = None
    try:
        p = _cooc_params(request.get_json(silent=True) or {})
        cond, params = _cooc_access(_cooc_institution_ids(p))
        seg_acc_sql, seg_acc_params = _segment_access_sql('seg_v')
        verifier_id = (current_user.id
                       if current_user.is_authenticated
                       and current_user.has_role('pam_verifier') else None)
        conn = get_pam_db_connection()
        if not _cooc_species_allowed(conn, p['species']):
            return jsonify({'error': 'Access denied to this species'}), 403
        result = cooc.run(
            conn,
            species=p['species'], start=p['start'], end=p['end'],
            window_s=p['window_s'], step_s=p['step_s'],
            min_distance_m=p['min_distance_m'], cluster_method=p['cluster_method'],
            min_conf=p['min_conf'], conf_column=p['conf_column'],
            access_condition=cond, access_params=params,
            biotope_ids=p['biotope_ids'], location_ids=p['location_ids'],
            min_locations=p['min_locations'],
            season_from=p['season_from'], season_to=p['season_to'],
            verifier_user_id=verifier_id, segment_access_sql=seg_acc_sql,
            segment_access_params=seg_acc_params,
            lang_code=lang_code, coords=CoordView(conn, current_user),
        )
        return jsonify(result)
    except cooc.CooccurrenceError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"api_cooccurrence_run error: {e}", exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500
    finally:
        if conn:
            conn.close()


@pam_bp.route('/<lang_code>/api/pam/cooccurrence/sweep', methods=['POST'])
@_pam_manager_required
def api_cooccurrence_sweep(lang_code):
    """Window-width sweep + the co-detection network for the map."""
    from . import cooccurrence as cooc

    conn = None
    try:
        p = _cooc_params(request.get_json(silent=True) or {})
        cond, params = _cooc_access(_cooc_institution_ids(p))
        conn = get_pam_db_connection()
        if not _cooc_species_allowed(conn, p['species']):
            return jsonify({'error': 'Access denied to this species'}), 403
        result = cooc.run_sweep(
            conn,
            species=p['species'], start=p['start'], end=p['end'],
            min_distance_m=p['min_distance_m'],
            min_conf=p['min_conf'], conf_column=p['conf_column'],
            access_condition=cond, access_params=params,
            biotope_ids=p['biotope_ids'], location_ids=p['location_ids'],
            season_from=p['season_from'], season_to=p['season_to'],
            sweep_min_s=p['sweep_min_s'], sweep_max_s=p['sweep_max_s'],
            sweep_step_s=p['sweep_step_s'], lang_code=lang_code, coords=CoordView(conn, current_user),
        )
        return jsonify(result)
    except cooc.CooccurrenceError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"api_cooccurrence_sweep error: {e}", exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500
    finally:
        if conn:
            conn.close()


@pam_bp.route('/<lang_code>/api/pam/cooccurrence/export')
@_pam_manager_required
def api_cooccurrence_export(lang_code):
    """The same two tables the CLI prototype writes, as a ZIP of CSVs.

    Unlike /run this keeps every window, not just the ones the map shows, so
    the export and the page can be checked against each other.
    """
    import zipfile
    from . import cooccurrence as cooc

    conn = None
    try:
        p = _cooc_params(request.args)
        cond, params = _cooc_access(_cooc_institution_ids(p))
        seg_acc_sql, seg_acc_params = _segment_access_sql('seg_v')
        verifier_id = (current_user.id
                       if current_user.is_authenticated
                       and current_user.has_role('pam_verifier') else None)
        conn = get_pam_db_connection()
        if not _cooc_species_allowed(conn, p['species']):
            return jsonify({'error': 'Access denied to this species'}), 403
        result = cooc.run(
            conn,
            species=p['species'], start=p['start'], end=p['end'],
            window_s=p['window_s'], step_s=p['step_s'],
            min_distance_m=p['min_distance_m'], cluster_method=p['cluster_method'],
            min_conf=p['min_conf'], conf_column=p['conf_column'],
            access_condition=cond, access_params=params,
            biotope_ids=p['biotope_ids'], location_ids=p['location_ids'],
            min_locations=p['min_locations'], detail_windows=None,
            season_from=p['season_from'], season_to=p['season_to'],
            verifier_user_id=verifier_id, segment_access_sql=seg_acc_sql,
            segment_access_params=seg_acc_params,
            lang_code=lang_code, coords=CoordView(conn, current_user),
        )
        if result.get('empty'):
            return jsonify({'error': 'Немає детекцій за цими фільтрами.'}), 400

        names = {loc['id']: loc for loc in result['locations']}
        xy = result['_xy']
        loc2cluster = result['_loc2cluster']
        selected = result['all_selected']
        per_window = result['all_per_window']
        min_locations = result['params']['min_locations']

        detail = io.StringIO()
        w = csv.writer(detail)
        w.writerow(['window_start_utc', 'location_id', 'location_name', 'lat', 'lon',
                    'x_proj', 'y_proj', 'cluster_id', 'counted', 'n_detections',
                    'positive_votes', 'n_confirmed', 'n_rejected',
                    'verification_level'])
        for s in result['all_windows']:
            if s['n_counted'] < min_locations:
                continue
            win = s['window_start']
            chosen = set(selected[win])
            cells = result['all_verif'].get(win, {})
            for lid, n_det in sorted(per_window[win].items()):
                loc = names[lid]
                c = cells.get(lid, {'votes': 0, 'confirmed': 0, 'rejected': 0})
                w.writerow([win.isoformat(), lid, loc['name'],
                            f"{loc['lat']:.6f}", f"{loc['lon']:.6f}",
                            f"{xy[lid][0]:.1f}", f"{xy[lid][1]:.1f}",
                            loc2cluster[lid], int(lid in chosen), n_det,
                            c['votes'], c['confirmed'], c['rejected'],
                            cooc.verification_level(c['votes'], c['confirmed'],
                                                    c['rejected'])])

        summary = io.StringIO()
        w = csv.writer(summary)
        w.writerow(['window_start_utc', 'n_counted', 'n_locations_raw',
                    'n_detections', 'n_verified', 'max_verification_level'])
        for s in result['all_windows']:
            w.writerow([s['window_start'].isoformat(), s['n_counted'],
                        s['n_locations_raw'], s['n_detections'],
                        s['n_verified'], s['max_level']])

        readme = (
            "Simultaneous PAM detections\n"
            "===========================\n"
            f"species          : {result['species']['name']} "
            f"(id {result['species']['id']})\n"
            f"period (UTC)     : {result['params']['start']} .. {result['params']['end']}\n"
            f"window / step    : {result['params']['window_s']} s / "
            f"{result['params']['step_s']} s\n"
            f"score            : {result['params']['conf_column']} >= "
            f"{result['params']['min_conf']}\n"
            f"min distance     : {result['params']['min_distance_m']:g} m "
            f"({result['params']['cluster_method']})\n"
            f"locations        : {result['n_locations']}\n"
            f"detections used  : {result['n_detections']}\n"
            f"windows          : {result['n_windows']} "
            f"(kept >= {min_locations}: {result['n_windows_kept']})\n"
            f"verified windows : {result['n_windows_verified']} carry at least one "
            f"human-confirmed detection at a counted location\n"
            f"max simultaneous : {result['max_counted']} well-separated location(s), "
            f"{result['max_raw']} before the spacing rule\n"
            f"map CRS          : {result['params']['crs']}\n\n"
            "n_counted is a LOWER BOUND on individuals calling in that window, "
            "not an abundance estimate.\n"
        )

        slug = result['species']['name'].lower().replace(' ', '_')
        base = (f"{slug}_{result['params']['window_s']}s_"
                f"{result['params']['start'][:10].replace('-', '')}-"
                f"{result['params']['end'][:10].replace('-', '')}")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr(f"{base}__windows_locations.csv", detail.getvalue())
            z.writestr(f"{base}__window_summary.csv", summary.getvalue())
            z.writestr(f"{base}__README.txt", readme)
        buf.seek(0)
        return send_file(buf, mimetype='application/zip', as_attachment=True,
                         download_name=f"{base}__cooccurrence.zip")
    except cooc.CooccurrenceError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"api_cooccurrence_export error: {e}", exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500
    finally:
        if conn:
            conn.close()
