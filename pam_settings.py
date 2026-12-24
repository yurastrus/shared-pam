# SPDX-License-Identifier: AGPL-3.0-only
"""Settings an admin may change in the interface, kept in pam_db.

Table ``pam_settings`` (key, value, updated_at, updated_by), created by
migration 0012 (scripts/init_pam_weighted_consensus.py). The trigger
update_segment_stats reads the same rows, so a value saved here applies to
the very next vote; the code defaults (consensus.py) are the fallback while
the table or the key is missing, and a stored value outside its range is
ignored (by the trigger too).

Port of camera_traps/ct_settings.py (copies are independent, may diverge).
Functions take a SQLAlchemy Connection to pam_db.
"""
import time
from datetime import datetime

from flask import current_app
from sqlalchemy import text

from .consensus import EXPERIENCE_K_DEFAULT, WEIGHTED_THRESHOLD_DEFAULT

TABLE = 'pam_settings'
CACHE_SECONDS = 30

THRESHOLD_KEY = 'weighted_consensus_threshold'
EXPERIENCE_K_KEY = 'verifier_experience_k'
AUTO_PRIORITY_KEY = 'auto_segment_priority_percent'
AUDIO_MIN_FREE_KEY = 'audio_min_free_gb'
AUDIO_BELOW_SAMPLE_KEY = 'audio_below_threshold_percent'
AUDIO_KEEP_DAYS_KEY = 'audio_keep_days'
# Managers let in to the audio upload page before it opens to all managers:
# user ids separated by commas (no UI). See audio_routes.can_open_audio_upload.
AUDIO_UPLOAD_USERS_KEY = 'audio_upload_user_ids'
MODE_KEY = 'consensus_mode'          # 'majority' switches the weights off (no UI)

# key -> (code default, min, max); ranges equal the trigger's.
SETTINGS = {
    # Below 1.0 nothing would change (two votes are needed anyway, a weight
    # is < 1); above 3.0 every segment would wait for four or more people.
    THRESHOLD_KEY: (WEIGHTED_THRESHOLD_DEFAULT, 1.0, 3.0),
    # weight = confirmed / (n + k): 0 = precision as is, larger = newcomers
    # stay newcomers longer.
    EXPERIENCE_K_KEY: (EXPERIENCE_K_DEFAULT, 0.0, 100.0),
    # Automatic cutting of uploaded audio: share of the segments picked by
    # benefit, the rest is random (segment_selection.choose_segments).
    AUTO_PRIORITY_KEY: (100.0, 0.0, 100.0),
    # Server-side audio: uploads stop below this much free space (after the
    # oldest classified files were replaced by segments early).
    AUDIO_MIN_FREE_KEY: (10.0, 1.0, 1000.0),
    # Share of the detections below a species' threshold that is kept, flagged.
    AUDIO_BELOW_SAMPLE_KEY: (1.0, 0.0, 100.0),
    # Days a file and its ordinary segments are kept on the server.
    AUDIO_KEEP_DAYS_KEY: (14.0, 1.0, 90.0),
}

_cache = {}   # key -> (read_at, value or None)


def forget():
    _cache.clear()


def table_ready(conn):
    try:
        return conn.execute(text('SELECT to_regclass(:t)'), {'t': TABLE}).scalar() is not None
    except Exception:
        return False


def get(conn, key):
    """Stored text value, or None (no table, no row, or an error)."""
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    value = None
    try:
        if table_ready(conn):
            value = conn.execute(text(f'SELECT value FROM {TABLE} WHERE key = :k'),
                                 {'k': key}).scalar()
    except Exception as exc:
        current_app.logger.warning(f'pam_settings read {key} failed: {exc}')
        value = None
    _cache[key] = (now, value)
    return value


def info(conn, key):
    """(value, updated_at, updated_by) of a stored key, uncached, or None."""
    if not table_ready(conn):
        return None
    row = conn.execute(text(
        f'SELECT value, updated_at, updated_by FROM {TABLE} WHERE key = :k'), {'k': key}).first()
    if row is None:
        return None
    updated_at = row[1]
    if isinstance(updated_at, str):
        updated_at = datetime.fromisoformat(updated_at)
    return row[0], updated_at, row[2]


def put(conn, key, value, user):
    """Insert or update a key (caller commits)."""
    now = datetime.now()
    updated = conn.execute(text(
        f'UPDATE {TABLE} SET value = :v, updated_at = :t, updated_by = :u WHERE key = :k'),
        {'k': key, 'v': str(value), 't': now, 'u': user}).rowcount
    if not updated:
        conn.execute(text(
            f'INSERT INTO {TABLE} (key, value, updated_at, updated_by) VALUES (:k, :v, :t, :u)'),
            {'k': key, 'v': str(value), 't': now, 'u': user})
    _cache.pop(key, None)


def fallback(key):
    return float(SETTINGS[key][0])


def parse(key, raw):
    """Float (2 decimals) within the setting's range, or None."""
    _default, lo, hi = SETTINGS[key]
    try:
        value = round(float(str(raw).replace(',', '.')), 2)
    except (TypeError, ValueError):
        return None
    return value if lo <= value <= hi else None


def value(conn, key):
    """The value in force: the stored one if valid, else the code default."""
    raw = get(conn, key)
    if raw is not None:
        parsed = parse(key, raw)
        if parsed is not None:
            return parsed
        current_app.logger.warning(f'pam_settings {key}={raw!r} ignored (out of range)')
    return fallback(key)


def weighted_threshold(conn):
    return value(conn, THRESHOLD_KEY)


def experience_k(conn):
    return value(conn, EXPERIENCE_K_KEY)


def auto_priority_percent(conn):
    return value(conn, AUTO_PRIORITY_KEY)


def weighted_mode(conn):
    """False when an admin switched the weights off with consensus_mode = 'majority'."""
    return (get(conn, MODE_KEY) or 'weighted').strip() != 'majority'


def audio_min_free_gb(conn):
    return value(conn, AUDIO_MIN_FREE_KEY)


def audio_below_sample_percent(conn):
    return value(conn, AUDIO_BELOW_SAMPLE_KEY)


def audio_keep_days(conn):
    return value(conn, AUDIO_KEEP_DAYS_KEY)


def audio_upload_user_ids(conn):
    """Ids of the managers named in ``audio_upload_user_ids``; anything unreadable is left out."""
    parts = str(get(conn, AUDIO_UPLOAD_USERS_KEY) or '').split(',')
    return {int(p) for p in parts if p.strip().isdigit()}
