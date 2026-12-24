# SPDX-License-Identifier: AGPL-3.0-only
"""Server-side audio processing, stage 3b: how long audio files stay on the server.

A file leaves the server only after its verification segments were cut (``cut_at``):
* when the owner's computer confirmed a verified copy (``synced_at``), or
* when the owner said no copy is needed (``no_copy``), or
* when it is older than ``audio_keep_days`` (default 14) since classification, or
* early, oldest first, when the free space is below the limit (``reclaim``).

Segment files are never touched here: they stay until verified.
Orphaned ``*.part`` files (an interrupted upload) are removed after a day.
"""
import os
import time

from sqlalchemy import text

from . import audio_ingest as ai
from . import pam_settings

PART_MAX_AGE_S = 24 * 3600

_REMOVABLE = """
    status = 'done' AND cut_at IS NOT NULL AND deleted_at IS NULL
"""


def _delete(app, conn, upload_id, stored_name):
    """Remove the file and stamp the row. Returns the bytes freed (0 if already gone)."""
    path = os.path.join(ai.inbox_dir(app), stored_name)
    freed = 0
    try:
        freed = os.path.getsize(path)
        os.remove(path)
    except FileNotFoundError:
        pass
    conn.execute(text('UPDATE audio_uploads SET deleted_at = now() WHERE id = :i'), {'i': upload_id})
    return freed


def cleanup(app, conn, log=print):
    """Delete what the rules allow. Returns {'deleted', 'freed', 'parts'}."""
    keep_days = pam_settings.audio_keep_days(conn)
    rows = conn.execute(text(f"""
        SELECT id, stored_name FROM audio_uploads
        WHERE {_REMOVABLE}
          AND (synced_at IS NOT NULL OR no_copy OR finished_at < now() - make_interval(days => :d))
        ORDER BY finished_at"""), {'d': int(keep_days)}).fetchall()
    freed = 0
    for upload_id, stored_name in rows:
        freed += _delete(app, conn, upload_id, stored_name)
    conn.commit()
    parts = 0
    inbox = ai.inbox_dir(app)
    for name in os.listdir(inbox):
        path = os.path.join(inbox, name)
        if name.endswith('.part') and time.time() - os.path.getmtime(path) > PART_MAX_AGE_S:
            os.remove(path)
            parts += 1
    if rows or parts:
        log(f'retention: {len(rows)} file(s) removed, {freed / ai.GB:.2f} GB freed, {parts} stale part file(s)')
    return {'deleted': len(rows), 'freed': freed, 'parts': parts}


def replaceable(conn):
    """True if some file could be removed early to make room."""
    return conn.execute(text(f'SELECT 1 FROM audio_uploads WHERE {_REMOVABLE} LIMIT 1')).scalar() is not None


def reclaim(app, conn, needed_bytes):
    """Early replacement by segments: delete the oldest classified and cut files until
    ``needed_bytes`` are free. Returns the bytes freed."""
    freed = 0
    rows = conn.execute(text(f"""
        SELECT id, stored_name FROM audio_uploads WHERE {_REMOVABLE}
        ORDER BY finished_at, id""")).fetchall()
    for upload_id, stored_name in rows:
        if freed >= needed_bytes:
            break
        freed += _delete(app, conn, upload_id, stored_name)
    conn.commit()
    return freed
