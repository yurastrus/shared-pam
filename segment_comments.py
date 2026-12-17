# SPDX-License-Identifier: AGPL-3.0-only
"""Verifier comments on verification segments (2026-12-17).

One free comment per (segment, user) in pam_db ``pam_segment_comments``
(migration 0018). Saved with every answer on /pam/verification/verify (yes, no,
don't know) and on "skip" (``/api/pam/segment-comment``), returned with the
segment as ``my_comment`` so a segment shown again brings the comment back.
An empty comment deletes the row. Without the table everything here is a no-op
and the page hides the field.
"""
from flask import abort, jsonify, request
from flask_login import current_user, login_required
from sqlalchemy import text

from app.utils.decorators import role_required

from . import pam_bp
from .utils import get_pam_db_connection

MAX_COMMENT_CHARS = 500


def clean_comment(value):
    """Stripped comment, or None for empty. ValueError if not text or too long."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('comment must be text')
    value = value.strip()
    if len(value) > MAX_COMMENT_CHARS:
        raise ValueError(f'comment: at most {MAX_COMMENT_CHARS} characters')
    return value or None


def comments_available(conn):
    return conn.execute(text("SELECT to_regclass('public.pam_segment_comments') IS NOT NULL")).scalar() is True


def get_comment(conn, segment_id, user_id):
    """The user's comment on the segment, or None (also without the table)."""
    if not comments_available(conn):
        return None
    value = conn.execute(text("""
        SELECT comment FROM pam_segment_comments WHERE segment_id = :s AND user_id = :u
    """), {'s': segment_id, 'u': user_id}).scalar()
    return value if isinstance(value, str) else None


def save_comment(conn, segment_id, user_id, comment):
    """Upsert (or delete when empty) inside the caller's transaction. False without the table."""
    if not comments_available(conn):
        return False
    if comment:
        conn.execute(text("""
            INSERT INTO pam_segment_comments (segment_id, user_id, comment)
            VALUES (:s, :u, :c)
            ON CONFLICT (segment_id, user_id)
            DO UPDATE SET comment = EXCLUDED.comment, updated_at = now()
            WHERE pam_segment_comments.comment IS DISTINCT FROM EXCLUDED.comment
        """), {'s': segment_id, 'u': user_id, 'c': comment})
    else:
        conn.execute(text("DELETE FROM pam_segment_comments WHERE segment_id = :s AND user_id = :u"),
                     {'s': segment_id, 'u': user_id})
    return True


@pam_bp.route('/<lang_code>/api/pam/segment-comment', methods=['POST'])
@login_required
@role_required('pam_verifier')
def api_segment_comment(lang_code):
    """Save the comment without an answer (the "skip" button)."""
    from .routes import segment_file_for_current_user
    data = request.get_json(silent=True) or {}
    segment_id = data.get('segment_id')
    if not isinstance(segment_id, int) or isinstance(segment_id, bool) or not 0 < segment_id < 2**63:
        return jsonify({'error': 'segment_id required'}), 400
    try:
        comment = clean_comment(data.get('comment'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    conn = get_pam_db_connection()
    try:
        # Only segments the user could be served (same rule as the audio).
        if not segment_file_for_current_user(conn, segment_id):
            abort(404)
        if not save_comment(conn, segment_id, current_user.id, comment):
            return jsonify({'error': 'comments table missing (scripts.init_pam_segment_comments)'}), 503
        conn.commit()
    finally:
        conn.close()
    return jsonify({'saved': True, 'comment': comment})
