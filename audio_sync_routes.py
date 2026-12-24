# SPDX-License-Identifier: AGPL-3.0-only
"""Server-side audio processing, stage 4: the API of the sync client on the owner's computer.

The client (separate repository ``pam-audio-sync``) lists the classified files, downloads
each one, checks its size and SHA-256 against the values stored at upload, and confirms.
A confirmed file (``synced_at``) may be deleted from the server by the retention rules.

Admin only: HTTP Basic ``username:password`` of an admin account over HTTPS (checked on
every request) or a logged-in admin session. Other people only upload (audio_routes).
"""
import os
import shutil

from flask import abort, current_app, jsonify, request, send_file
from flask_login import current_user
from sqlalchemy import text

from app.extensions import csrf, limiter

from . import audio_ingest as ai
from . import pam_settings
from .audio_auth import caller, limit_failed_logins
from . import pam_bp
from .utils import get_pam_db_connection


def _scope(write=False):
    """The sync API is for the owner's computer: admin credentials only, every file."""
    return caller(write=write, admin_only=True)


_READY = """u.status = 'done' AND u.cut_at IS NOT NULL AND u.deleted_at IS NULL
              AND u.synced_at IS NULL AND u.sha256 IS NOT NULL AND NOT u.no_copy"""


@pam_bp.route('/<lang_code>/api/pam/audio/sync/summary')
@limiter.limit('600/hour')
@limit_failed_logins
def api_audio_sync_summary(lang_code):
    """Per location: what can be downloaded now, what is still processed, what was copied.

    ``lost`` = files the server deleted (age or space) before anybody confirmed a copy.
    ``no_copy`` = files still here that will be deleted once cut, because no copy is needed.
    ``last_id`` = the newest upload counted here, for ``sync/no-copy``.
    ``expires_at`` = when the oldest waiting file reaches ``audio_keep_days``.
    """
    _scope()
    conn = get_pam_db_connection()
    try:
        days = int(pam_settings.audio_keep_days(conn))
        rows = [dict(r._mapping) for r in conn.execute(text(f"""
            SELECT u.location_id, l.location_name,
                   count(*) FILTER (WHERE {_READY}) AS ready,
                   COALESCE(sum(u.size_bytes) FILTER (WHERE {_READY}), 0)::bigint AS ready_bytes,
                   count(*) FILTER (WHERE u.deleted_at IS NULL AND u.synced_at IS NULL
                                    AND u.status <> 'failed' AND u.cut_at IS NULL AND NOT u.no_copy) AS processing,
                   count(*) FILTER (WHERE u.no_copy AND u.deleted_at IS NULL) AS no_copy,
                   max(u.id) AS last_id,
                   count(*) FILTER (WHERE u.status = 'failed' AND u.deleted_at IS NULL) AS failed,
                   count(*) FILTER (WHERE u.synced_at IS NOT NULL) AS copied,
                   COALESCE(sum(u.size_bytes) FILTER (WHERE u.synced_at IS NOT NULL), 0)::bigint AS copied_bytes,
                   count(*) FILTER (WHERE u.deleted_at IS NOT NULL AND u.synced_at IS NULL
                                    AND NOT u.no_copy) AS lost,
                   min(u.finished_at) FILTER (WHERE {_READY}) + make_interval(days => :d) AS expires_at
            FROM audio_uploads u LEFT JOIN locations l USING (location_id)
            GROUP BY u.location_id, l.location_name
            ORDER BY l.location_name, u.location_id"""), {'d': days})]
    finally:
        conn.close()
    for r in rows:
        r['expires_at'] = r['expires_at'].isoformat() if r['expires_at'] else None
    return jsonify({'locations': rows, 'keep_days': days})


@pam_bp.route('/<lang_code>/api/pam/audio/sync/space')
@limiter.limit('2000/hour')
@limit_failed_logins
def api_audio_sync_space(lang_code):
    """Room on the audio disk, in bytes. Admin only: managers do not see the server's disk.

    ``room`` = what fits before old recordings are replaced early (free above ``audio_min_free_gb``),
    ``audio`` = recordings on the server, ``leaving`` = those the next worker run deletes.
    """
    _scope()
    conn = get_pam_db_connection()
    try:
        limit = int(pam_settings.audio_min_free_gb(conn) * ai.GB)
        audio, leaving = conn.execute(text("""
            SELECT COALESCE(sum(size_bytes), 0)::bigint,
                   COALESCE(sum(size_bytes) FILTER (WHERE status = 'done' AND cut_at IS NOT NULL
                                                    AND (synced_at IS NOT NULL OR no_copy)), 0)::bigint
            FROM audio_uploads WHERE deleted_at IS NULL""")).one()
    finally:
        conn.close()
    disk = shutil.disk_usage(ai.inbox_dir(current_app))
    return jsonify({'free': disk.free, 'total': disk.total, 'room': max(0, disk.free - limit),
                    'audio': audio, 'leaving': leaving})


@pam_bp.route('/<lang_code>/api/pam/audio/sync/no-copy', methods=['POST'])
@csrf.exempt
@limiter.limit('600/hour')
@limit_failed_logins
def api_audio_sync_no_copy(lang_code):
    """The owner has these recordings already: ``{"location_id": ..., "last_id": ...}``.

    Marks the location's files up to ``last_id`` (what the person saw, not what arrived since).
    They leave the server once their segments are cut."""
    _scope(write=True)
    data = request.get_json(silent=True) or {}
    location_id, last_id = data.get('location_id'), data.get('last_id')
    if type(location_id) is not int or type(last_id) is not int:
        return jsonify({'error': 'location_id and last_id are required'}), 400
    conn = get_pam_db_connection()
    try:
        marked = conn.execute(text("""
            UPDATE audio_uploads SET no_copy = true
            WHERE location_id = :l AND id <= :i AND deleted_at IS NULL AND synced_at IS NULL AND NOT no_copy"""),
            {'l': location_id, 'i': last_id}).rowcount
        conn.commit()
    finally:
        conn.close()
    return jsonify({'marked': marked})


@pam_bp.route('/<lang_code>/api/pam/audio/sync/list')
@limiter.limit('2000/hour')
@limit_failed_logins
def api_audio_sync_list(lang_code):
    """Classified, cut, not yet confirmed files that are still on the server, 500 at a time.

    First the ones the server will delete first (oldest classified, as in ``audio_retention``).
    Optional ``exclude`` (location ids to leave out, comma-separated) and ``after`` (the last id
    of the previous page).
    """
    _scope()
    exclude = [int(p) for p in request.args.get('exclude', '').split(',') if p.strip().isdecimal()]
    conn = get_pam_db_connection()
    try:
        rows = [dict(r._mapping) for r in conn.execute(text(f"""
            SELECT u.id, u.original_name, u.stored_name, u.size_bytes, u.sha256, u.location_id,
                   l.location_name, u.recorded_at, u.duration_s
            FROM audio_uploads u LEFT JOIN locations l USING (location_id)
            WHERE {_READY} AND NOT (u.location_id = ANY(CAST(:skip AS bigint[])))
              AND (:after = 0 OR (u.finished_at, u.id) >
                   (SELECT a.finished_at, a.id FROM audio_uploads a WHERE a.id = :after))
            ORDER BY u.finished_at, u.id LIMIT 500"""),
            {'after': request.args.get('after', 0, type=int), 'skip': exclude})]
    finally:
        conn.close()
    for r in rows:
        r['recorded_at'] = r['recorded_at'].isoformat()
    return jsonify({'files': rows})


@pam_bp.route('/<lang_code>/api/pam/audio/sync/<int:upload_id>/file')
@limiter.limit('20000/hour')
@limit_failed_logins
def api_audio_sync_file(lang_code, upload_id):
    _scope()
    conn = get_pam_db_connection()
    try:
        row = conn.execute(text("""
            SELECT u.stored_name, u.original_name FROM audio_uploads u
            WHERE u.id = :i AND u.status = 'done' AND u.deleted_at IS NULL"""),
            {'i': upload_id}).first()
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
@limiter.limit('20000/hour')
@limit_failed_logins
def api_audio_sync_ack(lang_code, upload_id):
    """The client verified its copy: ``{"sha256": ..., "size": ...}`` must match the upload."""
    _scope(write=True)
    data = request.get_json(silent=True) or {}
    conn = get_pam_db_connection()
    try:
        row = conn.execute(text(
            'SELECT u.sha256, u.size_bytes, u.status FROM audio_uploads u WHERE u.id = :i'),
            {'i': upload_id}).first()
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
