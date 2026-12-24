# SPDX-License-Identifier: AGPL-3.0-only
"""Server-side audio processing, stage 1: receiving FLAC files into a queue.

The admin page converts recordings to FLAC in the browser and uploads them one
by one (``audio_routes``). This module holds the rules that do not depend on
Flask: where files live, how a file is checked, whether there is room for it,
and the queue rows. The BirdNET worker (stage 2) takes the queued rows.

Files live in ``<PAM_AUDIO_PATH>/inbox`` (default ``instance/pam_audio``), named
``<location_id>_<YYYYMMDD_HHMMSS>.flac``. A file is written as ``*.part`` and
renamed only when complete, so the worker never sees half a file.
"""
import os
import re
import shutil
import struct
from datetime import datetime

from sqlalchemy import text

# Hearable recorders write 24 or 48 kHz. 96 kHz and above is ultrasound (bats),
# which BirdNET cannot use and which would only fill the disk.
MAX_SAMPLE_RATE = 48000
MAX_FILE_BYTES = 300 * 1024 * 1024
MAX_DURATION_S = 3 * 3600
GB = 1024 ** 3

_NAME_TIME = re.compile(r'_(\d{8})_(\d{6})[A-Za-z]?\.[A-Za-z0-9]+$')


class Rejected(Exception):
    """A file that must not enter the queue. ``code`` is the HTTP status."""

    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def audio_root(app):
    return app.config.get('PAM_AUDIO_PATH') or os.path.join(app.instance_path, 'pam_audio')


def inbox_dir(app):
    path = os.path.join(audio_root(app), 'inbox')
    os.makedirs(path, exist_ok=True)
    return path


def parse_recorded_at(original_name):
    """Naive datetime from ``PREFIX_YYYYMMDD_HHMMSS[T].ext``, or None."""
    m = _NAME_TIME.search(os.path.basename(original_name or ''))
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), '%Y%m%d%H%M%S')
    except ValueError:
        return None


def stored_name_for(location_id, recorded_at):
    return f'{int(location_id)}_{recorded_at:%Y%m%d_%H%M%S}.flac'


def read_flac_info(path):
    """(sample_rate, channels, bits, total_samples) from the STREAMINFO block.

    Raises Rejected when the file is not a FLAC or has no usable header.
    """
    with open(path, 'rb') as f:
        head = f.read(8192)
    off = 0
    if head[:3] == b'ID3':
        size = ((head[6] & 0x7F) << 21) | ((head[7] & 0x7F) << 14) | ((head[8] & 0x7F) << 7) | (head[9] & 0x7F)
        off = 10 + size
    if head[off:off + 4] != b'fLaC' or len(head) < off + 42:
        raise Rejected('not a FLAC file')
    if head[off + 4] & 0x7F != 0 or struct.unpack('>I', b'\0' + head[off + 5:off + 8])[0] != 34:
        raise Rejected('FLAC header has no STREAMINFO')
    packed = int.from_bytes(head[off + 18:off + 26], 'big')
    rate = packed >> 44
    channels = ((packed >> 41) & 0x7) + 1
    bits = ((packed >> 36) & 0x1F) + 1
    total = packed & ((1 << 36) - 1)
    if rate <= 0:
        raise Rejected('FLAC header has no sample rate')
    return rate, channels, bits, total


def check_flac(path, size_bytes):
    """Validate a received file; returns (sample_rate, channels, duration_s)."""
    if size_bytes > MAX_FILE_BYTES:
        raise Rejected('file is too large', 413)
    rate, channels, _bits, total = read_flac_info(path)
    if rate > MAX_SAMPLE_RATE:
        raise Rejected(f'sample rate {rate} Hz: ultrasound is not processed', 422)
    if total <= 0:
        raise Rejected('FLAC header does not give the length')
    duration = total / rate
    if duration > MAX_DURATION_S:
        raise Rejected('recording is too long', 422)
    return rate, channels, duration


def free_bytes(path):
    return shutil.disk_usage(path).free


def reclaim_space(app, conn, needed_bytes):
    """Free room by replacing the oldest classified files with their segments
    ahead of schedule. Returns the bytes freed (see audio_retention.reclaim)."""
    from . import audio_retention
    return audio_retention.reclaim(app, conn, needed_bytes)


def ensure_room(app, conn, incoming_bytes):
    """Raise Rejected(507) unless ``incoming_bytes`` fit above the free-space limit."""
    from . import pam_settings
    path = inbox_dir(app)
    limit = int(pam_settings.audio_min_free_gb(conn) * GB)
    shortfall = limit + incoming_bytes - free_bytes(path)
    if shortfall > 0:
        reclaim_space(app, conn, shortfall)
        if limit + incoming_bytes - free_bytes(path) > 0:
            raise Rejected('not enough free space on the server', 507)


def _name_variants(name):
    stem, ext = os.path.splitext(name)
    return {name} | ({stem + e for e in ('.wav', '.WAV', '.flac', '.FLAC')}
                     if ext.lower() in ('.wav', '.flac') else set())


def has_room(app, conn):
    """Can the server take files now: free space above the limit, or old files to replace."""
    from . import audio_retention, pam_settings
    if free_bytes(inbox_dir(app)) > pam_settings.audio_min_free_gb(conn) * GB:
        return True
    return audio_retention.replaceable(conn)


def known_names(conn, names):
    """Which of ``names`` are already queued or present as recordings.

    The archive holds both .wav and .flac names, and a recording converted to FLAC
    is still the same recording: the extension is ignored."""
    wanted = {name: _name_variants(name) for name in names}
    if not wanted:
        return set()
    names = sorted(set().union(*wanted.values()))
    found = {r[0] for r in conn.execute(text(
        'SELECT original_name FROM audio_uploads WHERE original_name = ANY(:n)'), {'n': names})}
    found |= {r[0] for r in conn.execute(text(
        'SELECT filename FROM recordings WHERE filename = ANY(:n)'), {'n': names})}
    return {name for name, variants in wanted.items() if variants & found}


def enqueue(conn, *, original_name, stored_name, location_id, recorded_at,
            duration_s, sample_rate, channels, size_bytes, user_id, sha256=None, no_copy=False):
    """Insert the queue row. Returns its id, or None when this location and time are queued already."""
    return conn.execute(text("""
        INSERT INTO audio_uploads (original_name, stored_name, location_id, recorded_at,
            duration_s, sample_rate, channels, size_bytes, uploaded_by, sha256, no_copy)
        VALUES (:o, :s, :l, :t, :d, :r, :c, :b, :u, :h, :n)
        ON CONFLICT DO NOTHING RETURNING id"""),
        {'o': original_name, 's': stored_name, 'l': location_id, 't': recorded_at,
         'd': duration_s, 'r': sample_rate, 'c': channels, 'b': size_bytes,
         'u': user_id, 'h': sha256, 'n': bool(no_copy)}).scalar()


def queue_summary(conn, limit=60):
    counts = {r[0]: r[1] for r in conn.execute(text(
        'SELECT status, count(*) FROM audio_uploads GROUP BY 1'))}
    rows = [dict(r._mapping) for r in conn.execute(text("""
        SELECT u.id, u.original_name, u.status, u.error, u.attempts, u.size_bytes,
               u.uploaded_at, u.finished_at, u.detections_stored, u.detections_below_stored,
               l.location_name
        FROM audio_uploads u LEFT JOIN locations l USING (location_id)
        ORDER BY u.id DESC LIMIT :n"""), {'n': limit})]
    for r in rows:
        for k in ('uploaded_at', 'finished_at'):
            r[k] = r[k].isoformat() if r[k] else None
    return {'counts': counts, 'rows': rows}


def retry_failed(conn, upload_id):
    """Put a failed file back in the queue. True if a row changed."""
    return bool(conn.execute(text("""
        UPDATE audio_uploads SET status = 'queued', error = NULL
        WHERE id = :i AND status = 'failed'"""), {'i': upload_id}).rowcount)
