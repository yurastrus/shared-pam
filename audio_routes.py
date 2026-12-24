# SPDX-License-Identifier: AGPL-3.0-only
"""Pages and API for server-side audio processing (stage 1: the upload queue).

``/<lang>/pam/audio-upload`` (made like the camera-trap upload page: institution, location,
map with filters) converts recordings to FLAC in the browser and sends them one by one.
``/<lang>/pam/admin/audio`` (admin) shows the queue and holds the storage settings.
``/api/pam/audio/upload`` writes the body to the audio volume,
checks it and queues it (nginx spools the request on the system disk first).
The upload page is open to admins and to managers named one by one in ``pam_settings``
(``audio_upload_user_ids``) while the processing is being proven (``AUDIO_UPLOAD_MIN_ROLE``).
"""
import hashlib
import os
import uuid
from urllib.parse import unquote

from flask import abort, current_app, g, jsonify, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import text

from app.extensions import csrf, limiter
from app.models import Institution
from app.utils.decorators import role_required

from . import access as pam_access
from . import audio_ingest as ai
from . import pam_bp, pam_settings
from .audio_auth import caller, limit_failed_logins, may_use_location
from .utils import get_pam_db_connection

_CHUNK = 1 << 20

# Set to 'manager' to open the upload page (and its hub card) to managers: the page and the API
# already limit them to the locations of the institutions they manage.
AUDIO_UPLOAD_MIN_ROLE = 'admin'


def _notify_host_of_upload():
    """Let the host react to a running upload (biomon pauses photo classification).

    Optional callable in config ``PAM_ON_AUDIO_UPLOAD``; its failure never breaks an upload."""
    hook = current_app.config.get('PAM_ON_AUDIO_UPLOAD')
    if hook is None:
        return
    try:
        hook()
    except Exception as exc:
        current_app.logger.warning('PAM_ON_AUDIO_UPLOAD failed: %s', exc)


def _tables_ready(conn):
    return conn.execute(text("SELECT to_regclass('audio_uploads')")).scalar() is not None


def can_open_audio_upload(user):
    """Whether the upload page and its hub card are shown to ``user``."""
    if not user.is_authenticated:
        return False
    if pam_access.is_admin(user):
        return True
    # Always a manager of some PAM institution; a name on the list alone gives nothing.
    if not (user.has_role('manager') and pam_access.manages_any(user)):
        return False
    if AUDIO_UPLOAD_MIN_ROLE == 'manager':
        return True
    conn = get_pam_db_connection()
    try:
        return user.id in pam_settings.audio_upload_user_ids(conn)
    finally:
        conn.close()


def upload_locations(conn, institution_ids, lang_code='uk'):
    """Locations for the upload page with the number of recordings and their date span.

    ``institution_ids`` None = every location (admin). Points are exact: only managed
    locations are listed."""
    rows = conn.execute(text("""
        SELECT l.location_id, l.location_name, l.location_name_en, l.lat, l.lon,
               ARRAY(SELECT li.institution_id FROM location_institutions li
                     WHERE li.location_id = l.location_id ORDER BY 1) AS institution_ids,
               COALESCE(r.n, 0) AS n, r.first_day, r.last_day
        FROM locations l
        LEFT JOIN (SELECT location_id, count(*) AS n, min(datetime_start)::date AS first_day,
                          max(datetime_start)::date AS last_day
                   FROM recordings GROUP BY location_id) r ON r.location_id = l.location_id
        WHERE l.lat IS NOT NULL AND l.lon IS NOT NULL
          AND (:everything OR EXISTS (SELECT 1 FROM location_institutions li
                                      WHERE li.location_id = l.location_id AND li.institution_id = ANY(:ids)))
        ORDER BY l.location_name"""),
        {'everything': institution_ids is None, 'ids': list(institution_ids or [])})
    return [{
        'id': r.location_id,
        'name': (r.location_name_en if lang_code == 'en' else None) or r.location_name,
        'latitude': float(r.lat), 'longitude': float(r.lon),
        'institution_ids': list(r.institution_ids),
        'recording_count': int(r.n),
        'date_start': r.first_day.isoformat() if r.first_day else None,
        'date_end': r.last_day.isoformat() if r.last_day else None,
    } for r in rows]


@pam_bp.route('/<lang_code>/pam/audio-upload')
@login_required
def pam_audio_upload_page(lang_code):
    """Choose an institution and a location (list or map), then send recordings."""
    if not can_open_audio_upload(current_user):
        abort(403)
    g.lang_code = lang_code
    is_admin = pam_access.is_admin(current_user)
    institutions = (Institution.query.order_by(Institution.name_uk).all() if is_admin
                    else pam_access.manage_institutions(current_user))
    conn = get_pam_db_connection()
    try:
        ready = _tables_ready(conn)
        locations = upload_locations(
            conn, None if is_admin else pam_access.manage_institution_ids(current_user), lang_code)
        room = ready and ai.has_room(current_app, conn)
    finally:
        conn.close()
    return render_template(
        'pam_audio_upload.html', locations=locations, upload_allowed=room, is_admin=is_admin,
        institutions=[{'id': i.id, 'name': i.name_uk if lang_code == 'uk' else (i.name_en or i.name_uk)}
                      for i in institutions],
        max_sample_rate=ai.MAX_SAMPLE_RATE, max_file_mb=ai.MAX_FILE_BYTES // 1024 ** 2)


@pam_bp.route('/<lang_code>/pam/admin/audio')
@login_required
@role_required('admin')
def pam_audio_page(lang_code):
    """Queue of uploaded files and the storage settings."""
    g.lang_code = lang_code
    conn = get_pam_db_connection()
    try:
        ready = _tables_ready(conn)
    finally:
        conn.close()
    return render_template('pam_audio_ingest.html', ready=ready)


@pam_bp.route('/<lang_code>/api/pam/audio/queue')
@login_required
@role_required('admin')
def api_audio_queue(lang_code):
    conn = get_pam_db_connection()
    try:
        if not _tables_ready(conn):
            return jsonify({'error': 'audio tables missing (scripts.init_pam_audio_ingest)'}), 503
        out = ai.queue_summary(conn)
        out['settings'] = {
            'audio_min_free_gb': pam_settings.audio_min_free_gb(conn),
            'audio_below_threshold_percent': pam_settings.audio_below_sample_percent(conn),
            'audio_keep_days': pam_settings.audio_keep_days(conn),
        }
    finally:
        conn.close()
    out['free_gb'] = round(ai.free_bytes(ai.inbox_dir(current_app)) / ai.GB, 1)
    return jsonify(out)


@pam_bp.route('/<lang_code>/api/pam/audio/locations')
@csrf.exempt
@limiter.limit('300/hour')
@limit_failed_logins
def api_audio_locations(lang_code):
    """Institutions and locations the caller may upload to, for the desktop uploader.

    Admin: all; a manager by username:password: only what they manage (see audio_auth)."""
    _user, ids = caller()
    query = Institution.query.order_by(Institution.name_uk)
    if ids is not None:
        query = query.filter(Institution.id.in_(ids))
    conn = get_pam_db_connection()
    try:
        locations = upload_locations(conn, ids, lang_code)
    finally:
        conn.close()
    return jsonify({'institutions': [{'id': i.id, 'name': i.label(lang_code)} for i in query],
                    'locations': [{k: loc[k] for k in ('id', 'name', 'latitude', 'longitude',
                                                   'institution_ids', 'recording_count')}
                                  for loc in locations]})


@pam_bp.route('/<lang_code>/api/pam/audio/known', methods=['POST'])
@csrf.exempt
@limiter.limit('600/hour')
@limit_failed_logins
def api_audio_known(lang_code):
    """Which of the given file names are already queued or archived (for resuming).

    Admin, or a manager by username:password (see audio_auth)."""
    caller(write=True)
    names = (request.get_json(silent=True) or {}).get('names') or []
    if not isinstance(names, list) or len(names) > 5000:
        return jsonify({'error': 'names: a list of at most 5000'}), 400
    conn = get_pam_db_connection()
    try:
        if not _tables_ready(conn):
            return jsonify({'error': 'audio tables missing'}), 503
        known = ai.known_names(conn, [str(n) for n in names])
    finally:
        conn.close()
    return jsonify({'known': sorted(known)})


@pam_bp.route('/<lang_code>/api/pam/audio/upload', methods=['POST'])
@csrf.exempt
@limiter.limit('20000/hour')
@limit_failed_logins
def api_audio_upload(lang_code):
    """Body = one FLAC file. Headers: X-Original-Name (URL-encoded), X-Location-Id.

    Admin (any location) or a manager by username:password (locations of the
    institutions they manage in PAM). Anyone may write their own uploader.
    X-No-Copy: 1 (admin only, ignored from others): the recording leaves the server as soon as
    its segments are cut, because the owner has it already."""
    user, scope_ids = caller(write=True)
    original = os.path.basename(unquote(request.headers.get('X-Original-Name', '')).replace('\\', '/'))
    try:
        location_id = int(request.headers.get('X-Location-Id', ''))
    except ValueError:
        return jsonify({'error': 'X-Location-Id is required'}), 400
    recorded_at = ai.parse_recorded_at(original)
    if not original or recorded_at is None:
        return jsonify({'error': 'file name must contain _YYYYMMDD_HHMMSS'}), 400
    size = request.content_length
    if not size or size > ai.MAX_FILE_BYTES:
        return jsonify({'error': 'empty or too large body'}), 413 if size else 400

    conn = get_pam_db_connection()
    part = None
    try:
        if not _tables_ready(conn):
            return jsonify({'error': 'audio tables missing (scripts.init_pam_audio_ingest)'}), 503
        if conn.execute(text('SELECT 1 FROM locations WHERE location_id = :l'),
                        {'l': location_id}).scalar() is None:
            return jsonify({'error': 'unknown location'}), 400
        if not may_use_location(conn, scope_ids, location_id):
            return jsonify({'error': 'this location is not one of your institutions'}), 403
        if ai.known_names(conn, [original]):
            return jsonify({'error': 'already queued or in the archive', 'duplicate': True}), 409
        try:
            ai.ensure_room(current_app, conn, size)
        except ai.Rejected as e:
            return jsonify({'error': str(e)}), e.code
        # No open transaction while the body arrives: a slow one would be killed as idle.
        conn.rollback()
        _notify_host_of_upload()

        stored = ai.stored_name_for(location_id, recorded_at)
        inbox = ai.inbox_dir(current_app)
        part = os.path.join(inbox, f'{stored}.{uuid.uuid4().hex[:8]}.part')
        received = 0
        digest = hashlib.sha256()
        with open(part, 'wb') as out:
            while True:
                chunk = request.stream.read(_CHUNK)
                if not chunk:
                    break
                received += len(chunk)
                if received > ai.MAX_FILE_BYTES:
                    raise ai.Rejected('file is too large', 413)
                digest.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if received != size:
            raise ai.Rejected('upload was cut short', 400)
        rate, channels, duration = ai.check_flac(part, received)

        upload_id = ai.enqueue(conn, original_name=original, stored_name=stored,
                               location_id=location_id, recorded_at=recorded_at,
                               duration_s=duration, sample_rate=rate, channels=channels,
                               size_bytes=received, user_id=user.id,
                               sha256=digest.hexdigest(),
                               no_copy=scope_ids is None and request.headers.get('X-No-Copy') == '1')
        if upload_id is None:
            conn.rollback()
            return jsonify({'error': 'this location and time are already queued',
                            'duplicate': True}), 409
        os.replace(part, os.path.join(inbox, stored))
        part = None
        conn.commit()
        return jsonify({'id': upload_id, 'stored_name': stored,
                        'duration_s': round(duration, 1), 'sample_rate': rate}), 201
    except ai.Rejected as e:
        conn.rollback()
        return jsonify({'error': str(e)}), e.code
    finally:
        if part and os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
        conn.close()


@pam_bp.route('/<lang_code>/api/pam/audio/<int:upload_id>/retry', methods=['POST'])
@login_required
@role_required('admin')
def api_audio_retry(lang_code, upload_id):
    conn = get_pam_db_connection()
    try:
        changed = ai.retry_failed(conn, upload_id)
        conn.commit()
    finally:
        conn.close()
    if not changed:
        abort(404)
    return jsonify({'ok': True})


@pam_bp.route('/<lang_code>/api/pam/audio/settings', methods=['POST'])
@login_required
@role_required('admin')
def api_audio_settings(lang_code):
    data = request.get_json(silent=True) or {}
    keys = (pam_settings.AUDIO_MIN_FREE_KEY, pam_settings.AUDIO_BELOW_SAMPLE_KEY,
            pam_settings.AUDIO_KEEP_DAYS_KEY)
    parsed = {}
    for key in keys:
        if key in data:
            value = pam_settings.parse(key, data[key])
            if value is None:
                return jsonify({'error': f'{key} is out of range'}), 400
            parsed[key] = value
    conn = get_pam_db_connection()
    try:
        if not pam_settings.table_ready(conn):
            return jsonify({'error': 'pam_settings table missing'}), 503
        for key, value in parsed.items():
            pam_settings.put(conn, key, value, current_user.username)
        conn.commit()
    finally:
        conn.close()
    return jsonify({'ok': True, 'saved': parsed})
