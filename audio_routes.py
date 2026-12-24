# SPDX-License-Identifier: AGPL-3.0-only
"""Admin page and API for server-side audio processing (stage 1: the upload queue).

``/<lang>/pam/admin/audio`` converts recordings to FLAC in the browser and sends
them one by one; ``/api/pam/audio/upload`` writes the body to the audio volume,
checks it and queues it (nginx spools the request on the system disk first).
Admin only while the processing is being proven.
"""
import hashlib
import os
import uuid
from urllib.parse import unquote

from flask import abort, current_app, g, jsonify, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import text

from app.extensions import csrf, limiter
from app.utils.decorators import role_required

from . import audio_ingest as ai
from . import pam_bp, pam_settings
from .audio_auth import caller, limit_failed_logins, may_use_location
from .utils import get_pam_db_connection

_CHUNK = 1 << 20


def _tables_ready(conn):
    return conn.execute(text("SELECT to_regclass('audio_uploads')")).scalar() is not None


@pam_bp.route('/<lang_code>/pam/admin/audio')
@login_required
@role_required('admin')
def pam_audio_page(lang_code):
    g.lang_code = lang_code
    conn = get_pam_db_connection()
    try:
        ready = _tables_ready(conn)
        locations = [dict(r._mapping) for r in conn.execute(text(
            'SELECT location_id, location_name FROM locations ORDER BY location_name'))]
    finally:
        conn.close()
    return render_template('pam_audio_ingest.html', ready=ready, locations=locations,
                           max_sample_rate=ai.MAX_SAMPLE_RATE)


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
@limiter.limit('6000/hour')
@limit_failed_logins
def api_audio_upload(lang_code):
    """Body = one FLAC file. Headers: X-Original-Name (URL-encoded), X-Location-Id.

    Admin (any location) or a manager by username:password (locations of the
    institutions they manage in PAM). Anyone may write their own uploader."""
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
                               sha256=digest.hexdigest())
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
