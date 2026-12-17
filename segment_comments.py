# SPDX-License-Identifier: AGPL-3.0-only
"""Verifier comments on verification segments (2026-12-17).

One free comment per (segment, user) in pam_db ``pam_segment_comments``
(migration 0018). Saved with every answer on /pam/verification/verify (yes, no,
don't know) and on "skip" (``/api/pam/segment-comment``), returned with the
segment as ``my_comment`` so a segment shown again brings the comment back.
An empty comment deletes the row. Without the table everything here is a no-op
and the page hides the field.

Admins read all comments on ``/pam/admin/segment-comments`` (filters: author,
species, text; newest first; with the author's own answer and the audio).
"""
import os

from flask import abort, current_app, g, jsonify, render_template, request
from flask_babel import gettext as _
from flask_login import current_user, login_required
from sqlalchemy import text

from app.models import User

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


# --- Admin list ----------------------------------------------------------------------

PAGE_SIZE = 50


def count_comments(conn):
    """Number of stored comments; 0 without the table."""
    if not comments_available(conn):
        return 0
    return conn.execute(text("SELECT count(*) FROM pam_segment_comments")).scalar() or 0


def _verdict_label(result, has_vote):
    if not has_vote:
        return _('без відповіді (пропущено)')
    return {1: _('так'), 0: _('ні'), 2: _('не знаю')}.get(result, '—')


@pam_bp.route('/<lang_code>/pam/admin/segment-comments')
@login_required
@role_required('admin')
def pam_segment_comments_list(lang_code):
    """All verifier comments, newest first (admin)."""
    g.lang_code = lang_code
    user_id = request.args.get('user_id', type=int)
    species_id = request.args.get('species_id', type=int)
    q = (request.args.get('q') or '').strip()[:100]
    page = max(1, request.args.get('page', 1, type=int) or 1)

    where, params = [], {}
    if user_id:
        where.append('c.user_id = :user_id')
        params['user_id'] = user_id
    if species_id:
        where.append('seg.species_id = :species_id')
        params['species_id'] = species_id
    if q:
        where.append("c.comment ILIKE :q")
        params['q'] = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    where_sql = ('WHERE ' + ' AND '.join(where)) if where else ''

    available, rows, total, authors_ids, species_opts = False, [], 0, [], []
    conn = get_pam_db_connection()
    try:
        available = comments_available(conn)
        if available:
            base = """
                FROM pam_segment_comments c
                JOIN segments seg ON seg.id = c.segment_id
                JOIN species s ON s.species_id = seg.species_id
            """
            total = conn.execute(text("SELECT count(*) " + base + where_sql), params).scalar() or 0
            rows = conn.execute(text(f"""
                SELECT c.segment_id, c.user_id, c.comment, c.updated_at,
                       seg.filename, seg.file_path, seg.status, seg.recorded_date, seg.recorded_time,
                       seg.location_name, seg.verification_count, seg.positive_verifications,
                       s.scientific_name, s.common_name_uk, s.common_name_en,
                       l.location_name AS loc_name_uk, l.location_name_en AS loc_name_en,
                       sv.verification_result, (sv.id IS NOT NULL) AS has_vote
                {base}
                LEFT JOIN recordings r ON r.recording_id = seg.recording_id
                LEFT JOIN locations l ON l.location_id = r.location_id
                LEFT JOIN segment_verifications sv
                       ON sv.segment_id = c.segment_id AND sv.user_id = c.user_id
                {where_sql}
                ORDER BY c.updated_at DESC, c.segment_id DESC
                LIMIT :limit OFFSET :offset
            """), {**params, 'limit': PAGE_SIZE, 'offset': (page - 1) * PAGE_SIZE}).mappings().fetchall()
            authors_ids = [r[0] for r in conn.execute(text(
                "SELECT DISTINCT user_id FROM pam_segment_comments")).fetchall()]
            species_opts = conn.execute(text("""
                SELECT DISTINCT s.species_id, s.scientific_name, s.common_name_uk, s.common_name_en
                FROM pam_segment_comments c
                JOIN segments seg ON seg.id = c.segment_id
                JOIN species s ON s.species_id = seg.species_id
                ORDER BY s.scientific_name
            """)).mappings().fetchall()
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"PAM segment comments list: {e}")
        available = False
    finally:
        conn.close()

    # Authors live in the main database.
    names = {u.id: u.username for u in User.query.filter(User.id.in_(authors_ids))} if authors_ids else {}

    def species_name(r):
        common = r['common_name_en'] if lang_code == 'en' else r['common_name_uk']
        return f"{common} ({r['scientific_name']})" if common else r['scientific_name']

    items = []
    for r in rows:
        if lang_code == 'en':
            location = r['loc_name_en'] or r['loc_name_uk'] or r['location_name']
        else:
            location = r['loc_name_uk'] or r['location_name']
        items.append({
            'id': r['segment_id'],
            'filename': r['filename'],
            'status': r['status'],
            'species': species_name(r),
            'location_name': location or '',
            'recorded_date': r['recorded_date'],
            'recorded_time': r['recorded_time'],
            'verification_count': r['verification_count'] or 0,
            'positive_verifications': r['positive_verifications'] or 0,
            'has_audio': bool(r['file_path']) and os.path.exists(r['file_path']),
            'author': names.get(r['user_id'], f"#{r['user_id']}"),
            'verdict': _verdict_label(r['verification_result'], r['has_vote']),
            'updated_at': r['updated_at'],
            'comment': r['comment'],
        })
    pages = max(1, -(-total // PAGE_SIZE))
    return render_template(
        'pam_segment_comments.html', available=available, items=items, total=total,
        page=min(page, pages), pages=pages,
        authors=sorted(((uid, names.get(uid, f'#{uid}')) for uid in authors_ids), key=lambda x: x[1].lower()),
        species_options=[(r['species_id'], species_name(r)) for r in species_opts],
        selected={'user_id': user_id, 'species_id': species_id, 'q': q})
