# SPDX-License-Identifier: AGPL-3.0-only
"""Who is calling the audio API: a person, by HTTP Basic ``username:password`` or a session.

Checked on every request, so a disabled account or lost right stops at once. Used by the
upload API (managers of institutions, for their own locations) and the sync API (admin only).
"""
from flask import abort, current_app, request
from flask_login import current_user
from sqlalchemy import text

from app.extensions import csrf


def basic_user():
    """The user named by HTTP Basic credentials, or None. Active accounts only."""
    from app.extensions import bcrypt
    from app.models import User
    auth = request.authorization
    if not auth or auth.type != 'basic' or not auth.username or not auth.password:
        return None
    user = User.query.filter_by(username=auth.username).first()
    if user is None or not user.is_active:
        return None
    if not bcrypt.check_password_hash(user.password_hash, auth.password):
        return None
    return user


def caller(write=False, admin_only=False):
    """(user, institution ids the user manages in PAM, or None for all). Aborts 401/403.

    Basic credentials need no CSRF token; a browser session writing does.
    """
    user = basic_user()
    if user is None and current_user.is_authenticated:
        user = current_user
        if write and current_app.config.get('WTF_CSRF_ENABLED', True):
            csrf.protect()
    if user is None:
        abort(401)
    if user.has_role('admin'):
        return user, None
    if admin_only:
        abort(403)
    from .access import manage_institution_ids
    ids = manage_institution_ids(user)
    if not ids:
        abort(403)
    return user, list(ids)


def may_use_location(conn, ids, location_id):
    """True if ``ids`` is None (admin) or the location belongs to one of those institutions."""
    if ids is None:
        return True
    return conn.execute(text(
        'SELECT 1 FROM location_institutions WHERE location_id = :l AND institution_id = ANY(:i)'),
        {'l': location_id, 'i': list(ids)}).scalar() is not None
