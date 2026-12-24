# SPDX-License-Identifier: AGPL-3.0-only
"""Server-side audio processing, stage 4: the API of the sync client on the owner's computer.

The client (separate repository ``pam-audio-sync``) lists the classified files, downloads
each one, checks its size and SHA-256 against the values stored at upload, and confirms.
A confirmed file (``synced_at``) may be deleted from the server by the retention rules.

Admin only: HTTP Basic ``username:password`` of an admin account over HTTPS (checked on
every request) or a logged-in admin session. Other people only upload (audio_routes).
"""
import os

from flask import abort, current_app, jsonify, request, send_file
from flask_login import current_user
from sqlalchemy import text

from app.extensions import csrf, limiter

from . import audio_ingest as ai
from .audio_auth import caller
from . import pam_bp
from .utils import get_pam_db_connection


def _scope(write=False):
    """The sync API is for the owner's computer: admin credentials only, every file."""
    return caller(write=write, admin_only=True)


def _scope_sql(ids, alias='u'):
    return '', {}


@pam_bp.route('/<lang_code>/api/pam/audio/sync/list')
@limiter.limit('600/hour')
def api_audio_sync_list(lang_code):
    """Classified, cut, not yet confirmed files that are still on the server."""
    _user, ids = _scope()
    cond, params = _scope_sql(ids)
    conn = get_pam_db_connection()
    try:
        rows = [dict(r._mapping) for r in conn.execute(text("""
            SELECT u.id, u.original_name, u.stored_name, u.size_bytes, u.sha256, u.location_id,
                   l.location_name, u.recorded_at, u.duration_s
            FROM audio_uploads u LEFT JOIN locations l USING (location_id)
            WHERE u.status = 'done' AND u.cut_at IS NOT NULL AND u.deleted_at IS NULL
              AND u.synced_at IS NULL AND u.sha256 IS NOT NULL
            """ + cond + """
            ORDER BY u.id LIMIT 500"""), params)]
    finally:
        conn.close()
    for r in rows:
        r['recorded_at'] = r['recorded_at'].isoformat()
    return jsonify({'files': rows})


@pam_bp.route('/<lang_code>/api/pam/audio/sync/<int:upload_id>/file')
@limiter.limit('600/hour')
def api_audio_sync_file(lang_code, upload_id):
    _user, ids = _scope()
    cond, params = _scope_sql(ids)
    conn = get_pam_db_connection()
    try:
        row = conn.execute(text("""
            SELECT u.stored_name, u.original_name FROM audio_uploads u
            WHERE u.id = :i AND u.status = 'done' AND u.deleted_at IS NULL""" + cond),
            {'i': upload_id, **params}).first()
    finally:
        conn.close()
    if row is None:
        abort(404)
    path = os.path.join(ai.inbox_dir(current_app), row[0])
    if not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype='audio/flac', conditional=True, download_name=row[0])


@pam_bp.route('/<lang_code>/api/pam/audio/sync/<int:upload_id>/ack', methods=['POST'])
@csrf.exempt
@limiter.limit('600/hour')
def api_audio_sync_ack(lang_code, upload_id):
    """The client verified its copy: ``{"sha256": ..., "size": ...}`` must match the upload."""
    _user, ids = _scope(write=True)
    cond, params = _scope_sql(ids)
    data = request.get_json(silent=True) or {}
    conn = get_pam_db_connection()
    try:
        row = conn.execute(text(
            'SELECT u.sha256, u.size_bytes, u.status FROM audio_uploads u WHERE u.id = :i' + cond),
            {'i': upload_id, **params}).first()
        if row is None or row[2] != 'done':
            abort(404)
        if str(data.get('sha256', '')).lower() != (row[0] or '') or data.get('size') != row[1]:
            return jsonify({'error': 'the copy does not match the upload'}), 409
        conn.execute(text('UPDATE audio_uploads SET synced_at = COALESCE(synced_at, now()) WHERE id = :i'),
                     {'i': upload_id})
        conn.commit()
    finally:
        conn.close()
    return jsonify({'ok': True})
