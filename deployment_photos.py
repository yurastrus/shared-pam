# SPDX-License-Identifier: AGPL-3.0-only
"""Photos of a deployment attached to a PAM service visit.

One person installs a recorder, another services it and has to find it: a few
photos of the spot (the tree, the strap, the view from the path) help. Any
visit, whatever its purpose, may carry photos.

Storage: files live on the server disk, next to (not inside) the CT photo and
PAM segment folders::

    <DEPLOYMENT_PHOTOS_PATH>/pam/<location_id>/<visit_id>/<key>.jpg
    <DEPLOYMENT_PHOTOS_PATH>/pam/<location_id>/<visit_id>/<key>_thumb.jpg

``DEPLOYMENT_PHOTOS_PATH`` comes from the app config; without it the root is
derived from ``PAM_UPLOAD_PATH`` (``<volume>/pam_data_import/segments`` ->
``<volume>/deployment_photos``), so a host that never set the key still puts
the files on the data volume. The CT module keeps its own copy of this code
(``camera_traps/deployment_photos.py``, folder ``camera_traps``): the
submodules never import each other.

Every photo is re-encoded on upload: orientation applied, downscaled to
``MAX_SIDE`` px, EXIF dropped (phone photos carry GPS, and the exact spot is
what the coordinate blur hides from non-managers).

Graceful degradation: without the table (``scripts.init_deployment_photos``
not run yet) the feature reports itself unavailable and the pages simply show
no photos; nothing else changes.
"""
import io
import os
import shutil
import time
import uuid

from flask import current_app
from sqlalchemy import text

MODULE_FOLDER = 'pam'
MAX_PHOTOS_PER_VISIT = 10
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_SIDE = 2048
THUMB_SIDE = 320
JPEG_QUALITY = 85
THUMB_QUALITY = 78
# Shown on the service plan: the newest photos of each location.
PLAN_PHOTOS_PER_LOCATION = 8

DDL = """
CREATE TABLE IF NOT EXISTS service_visit_photos (
    id SERIAL PRIMARY KEY,
    visit_id INTEGER NOT NULL REFERENCES service_visits(id) ON DELETE CASCADE,
    location_id INTEGER NOT NULL,
    file_key VARCHAR(32) NOT NULL UNIQUE,
    original_name VARCHAR(255),
    width INTEGER,
    height INTEGER,
    size_bytes INTEGER,
    user_id INTEGER NOT NULL,
    uploaded_at TIMESTAMP NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_service_visit_photos_visit ON service_visit_photos (visit_id);
CREATE INDEX IF NOT EXISTS idx_service_visit_photos_location
    ON service_visit_photos (location_id, uploaded_at DESC);
"""


class PhotoError(ValueError):
    """Upload rejected; the message can be shown to the user."""


# ── storage ──────────────────────────────────────────────────────────────

def photos_root():
    """Root folder of deployment photos of every module (not yet ``/pam``)."""
    cfg = current_app.config
    root = cfg.get('DEPLOYMENT_PHOTOS_PATH')
    if root:
        return root
    upload = cfg.get('PAM_UPLOAD_PATH')
    if upload:
        # <volume>/pam_data_import/segments -> <volume>/deployment_photos
        return os.path.join(os.path.dirname(os.path.dirname(os.path.normpath(upload))),
                            'deployment_photos')
    return os.path.join(current_app.instance_path, 'deployment_photos')


def visit_folder(root, location_id, visit_id):
    return os.path.join(root, MODULE_FOLDER, str(int(location_id)), str(int(visit_id)))


def file_path(root, location_id, visit_id, file_key, size):
    """Absolute path of one stored file; ``size`` is 'full' or 'thumb'."""
    if not file_key.isalnum():
        raise ValueError('bad file key')
    name = f'{file_key}_thumb.jpg' if size == 'thumb' else f'{file_key}.jpg'
    return os.path.join(visit_folder(root, location_id, visit_id), name)


def process_image(data):
    """Return (full_jpeg, thumb_jpeg, width, height) from uploaded bytes.

    Raises PhotoError if the bytes are not an image Pillow can read.
    """
    from PIL import Image, ImageOps, UnidentifiedImageError
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            img = ImageOps.exif_transpose(img)
            if img.mode not in ('RGB', 'L'):
                # Flatten transparency onto white, not black.
                if img.mode in ('RGBA', 'LA', 'P'):
                    img = img.convert('RGBA')
                    bg = Image.new('RGB', img.size, (255, 255, 255))
                    bg.paste(img, mask=img.split()[-1])
                    img = bg
                else:
                    img = img.convert('RGB')
            full = img.copy()
            full.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
            thumb = img.copy()
            thumb.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.LANCZOS)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, ValueError) as e:
        raise PhotoError('Файл не є зображенням або пошкоджений.') from e

    def encode(im, quality):
        buf = io.BytesIO()
        # No exif= argument: the saved file carries no EXIF (and no GPS).
        im.save(buf, 'JPEG', quality=quality, optimize=True, progressive=True)
        return buf.getvalue()

    return encode(full, JPEG_QUALITY), encode(thumb, THUMB_QUALITY), full.width, full.height


def write_files(root, location_id, visit_id, file_key, full, thumb):
    folder = visit_folder(root, location_id, visit_id)
    os.makedirs(folder, exist_ok=True)
    for size, data in (('full', full), ('thumb', thumb)):
        path = file_path(root, location_id, visit_id, file_key, size)
        tmp = path + '.part'
        with open(tmp, 'wb') as fh:
            fh.write(data)
        os.replace(tmp, path)


def remove_files(root, location_id, visit_id, file_key=None):
    """Delete one photo's files, or the whole visit folder. Never raises."""
    try:
        if file_key is None:
            shutil.rmtree(visit_folder(root, location_id, visit_id), ignore_errors=True)
            return
        for size in ('full', 'thumb'):
            try:
                os.remove(file_path(root, location_id, visit_id, file_key, size))
            except FileNotFoundError:
                pass
    except Exception:  # noqa: BLE001 - a stray file must not break the request
        current_app.logger.warning('Could not remove deployment photo files', exc_info=True)


# ── database ─────────────────────────────────────────────────────────────

_TABLE_CACHE = {'checked_at': 0.0, 'exists': False}
_TABLE_TTL = 60.0


def table_exists(conn):
    """True once ``service_visit_photos`` exists (re-checked every minute
    while missing, so running the init script needs no reload)."""
    now = time.monotonic()
    if _TABLE_CACHE['exists']:
        return True
    if _TABLE_CACHE['checked_at'] and now - _TABLE_CACHE['checked_at'] < _TABLE_TTL:
        return False
    try:
        exists = conn.execute(text("SELECT to_regclass('service_visit_photos') IS NOT NULL")).scalar() is True
    except Exception:  # noqa: BLE001 - not PostgreSQL or no rights: treat as missing
        exists = False
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
    _TABLE_CACHE.update(checked_at=now, exists=bool(exists))
    return bool(exists)


def reset_table_cache():
    _TABLE_CACHE.update(checked_at=0.0, exists=False)


def count_for_visit(conn, visit_id):
    return conn.execute(text("SELECT COUNT(*) FROM service_visit_photos WHERE visit_id = :v"),
                        {'v': visit_id}).scalar() or 0


def add_photo(conn, *, visit_id, location_id, user_id, data, original_name, root):
    """Store one upload; returns the new row as a dict. Caller commits.

    The files are written first and the row inserted after, so a failed
    insert leaves at most an orphan file (removed here), never a row whose
    file is missing.
    """
    if not data:
        raise PhotoError('Порожній файл.')
    if len(data) > MAX_UPLOAD_BYTES:
        raise PhotoError('Файл завеликий (до 25 МБ).')
    if count_for_visit(conn, visit_id) >= MAX_PHOTOS_PER_VISIT:
        raise PhotoError(f'До одного візиту можна додати не більше {MAX_PHOTOS_PER_VISIT} фото.')
    full, thumb, width, height = process_image(data)
    key = uuid.uuid4().hex
    write_files(root, location_id, visit_id, key, full, thumb)
    try:
        row = conn.execute(text("""
            INSERT INTO service_visit_photos
                (visit_id, location_id, file_key, original_name, width, height, size_bytes, user_id)
            VALUES (:visit_id, :location_id, :key, :name, :w, :h, :size, :user_id)
            RETURNING id
        """), {'visit_id': visit_id, 'location_id': location_id, 'key': key,
               'name': (original_name or '')[:255] or None, 'w': width, 'h': height,
               'size': len(full), 'user_id': user_id}).fetchone()
    except Exception:
        remove_files(root, location_id, visit_id, key)
        raise
    return {'id': row[0], 'visit_id': visit_id, 'location_id': location_id, 'file_key': key,
            'width': width, 'height': height}


def get_photo(conn, photo_id):
    return conn.execute(text("""
        SELECT id, visit_id, location_id, file_key, user_id, uploaded_at
        FROM service_visit_photos WHERE id = :id
    """), {'id': photo_id}).fetchone()


def delete_photo_row(conn, photo_id):
    conn.execute(text("DELETE FROM service_visit_photos WHERE id = :id"), {'id': photo_id})


def photos_by_visit(conn, visit_ids):
    """{visit_id: [row, ...]} oldest first, for the service history."""
    if not visit_ids:
        return {}
    out = {}
    for r in conn.execute(text("""
        SELECT id, visit_id, location_id, file_key, uploaded_at
        FROM service_visit_photos WHERE visit_id = ANY(:ids)
        ORDER BY visit_id, uploaded_at, id
    """), {'ids': list(visit_ids)}):
        out.setdefault(r.visit_id, []).append(r)
    return out


def latest_by_location(conn, location_ids, per_location=PLAN_PHOTOS_PER_LOCATION):
    """{location_id: [row, ...]} newest visits first, for the service plan."""
    if not location_ids:
        return {}
    out = {}
    for r in conn.execute(text("""
        SELECT id, visit_id, location_id, file_key, visit_datetime FROM (
            SELECT p.id, p.visit_id, p.location_id, p.file_key, sv.visit_datetime,
                   ROW_NUMBER() OVER (PARTITION BY p.location_id
                                      ORDER BY sv.visit_datetime DESC, p.id) AS rn
            FROM service_visit_photos p
            JOIN service_visits sv ON sv.id = p.visit_id
            WHERE p.location_id = ANY(:ids)
        ) x WHERE rn <= :n
        ORDER BY location_id, visit_datetime DESC, id
    """), {'ids': list(location_ids), 'n': per_location}):
        out.setdefault(r.location_id, []).append(r)
    return out


def photo_json(row, lang_code, visit_date=None):
    """URLs the browser needs; files are never addressed by path."""
    base = f'/{lang_code}/pam/service-visit-photo/{row.id}'
    item = {'id': row.id, 'thumb': f'{base}/thumb', 'full': f'{base}/full'}
    if visit_date is not None:
        item['date'] = visit_date.strftime('%d.%m.%Y')
    return item
