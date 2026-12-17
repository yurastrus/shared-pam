# SPDX-License-Identifier: AGPL-3.0-only
"""Routes for custom spectrograms on the verification page (2026-12-17).

* ``/audio/spectrograms/<id>/view``: a spectrogram of one segment with frequency
  bands, colour map, cleaning and contrast chosen by the verifier, rendered on
  the fly (``spectro_view.render_view``), never stored. The default image keeps
  its own cached route (``routes.serve_spectrogram_image``).
* ``/api/pam/spectrogram-presets``: band presets. Global presets are seen by every
  PAM verifier and saved / deleted only by an admin. Personal presets (since the
  0016 migration) are saved by any verifier and seen / deleted only by their owner.
* ``/api/pam/spectrogram-settings``: the verifier's last view (bands, colours,
  cleaning, theme) in pam_db, so it follows the login between browsers.
"""
import json
import os

from flask import Response, abort, current_app, g, jsonify, request
from flask_login import current_user, login_required
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.utils.decorators import role_required

from . import pam_bp
from . import spectro_view as sv
from .routes import _confine_to_pam_base, segment_file_for_current_user
from .utils import get_pam_db_connection

# Longer files are refused: verification segments are 3 s or 10 s.
MAX_VIEW_SECONDS = 120
PRESET_NAME_MAX = 80


def _is_admin():
    return current_user.is_authenticated and current_user.has_role('admin')


@pam_bp.route('/<lang_code>/audio/spectrograms/<int:segment_id>/view')
@login_required
@role_required('pam_verifier')
def serve_spectrogram_view(lang_code, segment_id):
    """A custom spectrogram of one segment, PNG rendered in memory."""
    try:
        view = sv.parse_view(request.args)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    conn = get_pam_db_connection()
    try:
        path = segment_file_for_current_user(conn, segment_id)
    finally:
        conn.close()
    if not path:
        abort(404)
    path = _confine_to_pam_base(path)
    if not os.path.exists(path):
        abort(404)
    try:
        import soundfile as sf
        info = sf.info(path)
        if info.frames / max(info.samplerate, 1) > MAX_VIEW_SECONDS:
            return jsonify({'error': 'segment too long for a custom view'}), 413
    except Exception:
        pass    # unreadable header: render_view falls back to librosa or fails below
    try:
        png = sv.render_view(path, view)
    except Exception as e:
        current_app.logger.error(f"Custom spectrogram failed for segment {segment_id}: {e}")
        abort(500)
    resp = Response(png, mimetype='image/png')
    # The image depends only on the file and the query string: let the browser
    # keep it while the verifier flips between views of the same segment.
    resp.headers['Cache-Control'] = 'private, max-age=3600'
    return resp


# --- Presets ---------------------------------------------------------------

# A verifier may keep this many personal presets (the list is a dropdown).
MAX_PERSONAL_PRESETS = 30


def _schema(conn):
    """(presets table, personal presets column, settings table) present in pam_db."""
    row = conn.execute(text("""
        SELECT to_regclass('public.pam_spectrogram_presets') IS NOT NULL,
               EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'pam_spectrogram_presets' AND column_name = 'owner_user_id'),
               to_regclass('public.pam_spectrogram_user_settings') IS NOT NULL
    """)).fetchone()
    return bool(row[0]), bool(row[1]), bool(row[2])


def _preset_payload(row, lang_code, personal_schema=True):
    name = (row.name_en or row.name_uk) if lang_code == 'en' else row.name_uk
    bands = row.bands if isinstance(row.bands, list) else json.loads(row.bands)
    owner = getattr(row, 'owner_user_id', None) if personal_schema else None
    scope = 'global' if owner is None else 'mine'
    return {'id': row.id, 'name': name, 'name_uk': row.name_uk, 'name_en': row.name_en,
            'bands': bands, 'scope': scope,
            'can_delete': scope == 'mine' or _is_admin()}


def list_presets(conn, lang_code, user_id=None):
    """Global presets, then the user's own, in display order; None without the table."""
    table, personal, _ = _schema(conn)
    if not table:
        return None
    if personal:
        rows = conn.execute(text("""
            SELECT id, name_uk, name_en, bands, owner_user_id FROM pam_spectrogram_presets
            WHERE owner_user_id IS NULL OR owner_user_id = :uid
            ORDER BY owner_user_id IS NOT NULL, sort_order, name_uk
        """), {'uid': user_id}).fetchall()
    else:
        rows = conn.execute(text("""
            SELECT id, name_uk, name_en, bands FROM pam_spectrogram_presets
            ORDER BY sort_order, name_uk
        """)).fetchall()
    return [_preset_payload(r, lang_code, personal) for r in rows]


@pam_bp.route('/<lang_code>/api/pam/spectrogram-presets', methods=['GET'])
@login_required
@role_required('pam_verifier')
def api_spectrogram_presets(lang_code):
    conn = get_pam_db_connection()
    try:
        presets = list_presets(conn, lang_code, current_user.id)
        _, personal, _ = _schema(conn) if presets is not None else (False, False, False)
    finally:
        conn.close()
    return jsonify({'available': presets is not None, 'presets': presets or [],
                    'can_edit': _is_admin(),          # may save / delete global presets
                    'can_save_personal': personal})


@pam_bp.route('/<lang_code>/api/pam/spectrogram-presets', methods=['POST'])
@login_required
@role_required('pam_verifier')
def api_spectrogram_preset_create(lang_code):
    """Save a preset: ``scope`` "mine" (any verifier) or "global" (admin only)."""
    data = request.get_json(silent=True) or {}
    scope = data.get('scope') or ('global' if _is_admin() and 'scope' not in data else 'mine')
    if scope not in ('mine', 'global'):
        return jsonify({'error': 'scope is "mine" or "global"'}), 400
    if scope == 'global' and not _is_admin():
        abort(403)
    name_uk = (data.get('name_uk') or '').strip()
    name_en = (data.get('name_en') or '').strip() or None
    if not name_uk or len(name_uk) > PRESET_NAME_MAX or (name_en and len(name_en) > PRESET_NAME_MAX):
        return jsonify({'error': f'name: 1 to {PRESET_NAME_MAX} characters'}), 400
    try:
        bands = sv.parse_bands(data.get('bands'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if not bands:
        return jsonify({'error': 'a preset needs at least one band'}), 400
    conn = get_pam_db_connection()
    try:
        table, personal, _ = _schema(conn)
        if not table or (scope == 'mine' and not personal):
            return jsonify({'error': 'presets table missing (scripts.init_pam_spectrogram_presets)'}), 503
        owner = current_user.id if scope == 'mine' else None
        if owner is not None:
            count = conn.execute(text("SELECT count(*) FROM pam_spectrogram_presets WHERE owner_user_id = :o"),
                                 {'o': owner}).scalar()
            if count >= MAX_PERSONAL_PRESETS:
                return jsonify({'error': f'at most {MAX_PERSONAL_PRESETS} personal presets'}), 400
        params = {'name_uk': name_uk, 'name_en': name_en,
                  'bands': json.dumps(sv.preset_bands_json(bands)),
                  'created_by': current_user.username, 'owner': owner}
        owner_cols = (', owner_user_id', ', :owner') if personal else ('', '')
        try:
            row = conn.execute(text(f"""
                INSERT INTO pam_spectrogram_presets (name_uk, name_en, bands, sort_order, created_by{owner_cols[0]})
                VALUES (:name_uk, :name_en, CAST(:bands AS jsonb),
                        COALESCE((SELECT MAX(sort_order) FROM pam_spectrogram_presets), 0) + 10,
                        :created_by{owner_cols[1]})
                RETURNING id, name_uk, name_en, bands{', owner_user_id' if personal else ''}
            """), params).fetchone()
            conn.commit()
        except IntegrityError:
            conn.rollback()
            return jsonify({'error': 'a preset with this name already exists'}), 409
        return jsonify({'preset': _preset_payload(row, lang_code, personal)}), 201
    finally:
        conn.close()


@pam_bp.route('/<lang_code>/api/pam/spectrogram-presets/<int:preset_id>', methods=['DELETE'])
@login_required
@role_required('pam_verifier')
def api_spectrogram_preset_delete(lang_code, preset_id):
    """Delete one's own personal preset, or (admin) a global one. Others' presets: 404."""
    conn = get_pam_db_connection()
    try:
        table, personal, _ = _schema(conn)
        if not table:
            return jsonify({'error': 'presets table missing'}), 503
        if personal:
            row = conn.execute(text("SELECT owner_user_id FROM pam_spectrogram_presets WHERE id = :id"),
                               {'id': preset_id}).fetchone()
            if not row or (row[0] is not None and row[0] != current_user.id):
                abort(404)
            if row[0] is None and not _is_admin():
                abort(403)
        elif not _is_admin():
            abort(403)
        deleted = conn.execute(text("DELETE FROM pam_spectrogram_presets WHERE id = :id"),
                               {'id': preset_id}).rowcount
        conn.commit()
    finally:
        conn.close()
    if not deleted:
        abort(404)
    return jsonify({'deleted': preset_id})


# --- Per-user settings ---------------------------------------------------------

def clean_settings(data):
    """Whitelisted, validated copy of the settings the page keeps (ValueError if malformed)."""
    if not isinstance(data, dict):
        raise ValueError('settings must be an object')
    out = {}
    bands = sv.parse_bands(data.get('bands'))
    out['bands'] = sv.preset_bands_json(bands) if bands else None
    preset_id = data.get('presetId')
    out['presetId'] = preset_id if isinstance(preset_id, int) and not isinstance(preset_id, bool) else None
    cmap = data.get('cmap', 'magma')
    if cmap not in sv.COLORMAPS:
        raise ValueError('unknown colour map')
    out['cmap'] = cmap
    contrast = data.get('contrast', 0)
    if isinstance(contrast, bool) or not isinstance(contrast, (int, float)) \
            or not sv.CONTRAST_MIN <= contrast <= sv.CONTRAST_MAX:
        raise ValueError('contrast out of range')
    out['contrast'] = int(contrast)
    out['denoise'] = bool(data.get('denoise'))
    out['cleanAudio'] = bool(data.get('cleanAudio'))
    theme = data.get('theme', 'light')
    if theme not in ('light', 'dark'):
        raise ValueError('theme is "light" or "dark"')
    out['theme'] = theme
    return out


def load_user_settings(conn, user_id):
    """The user's saved settings, or None (nothing saved, no table, or unreadable)."""
    try:
        if not _schema(conn)[2]:
            return None
        row = conn.execute(text("SELECT settings FROM pam_spectrogram_user_settings WHERE user_id = :u"),
                           {'u': user_id}).fetchone()
        if not row:
            return None
        settings = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        return clean_settings(settings)
    except Exception:
        conn.rollback()
        return None


@pam_bp.route('/<lang_code>/api/pam/spectrogram-settings', methods=['GET'])
@login_required
@role_required('pam_verifier')
def api_spectrogram_settings(lang_code):
    conn = get_pam_db_connection()
    try:
        available = _schema(conn)[2]
        settings = load_user_settings(conn, current_user.id) if available else None
    finally:
        conn.close()
    return jsonify({'available': available, 'settings': settings})


@pam_bp.route('/<lang_code>/api/pam/spectrogram-settings', methods=['PUT'])
@login_required
@role_required('pam_verifier')
def api_spectrogram_settings_save(lang_code):
    try:
        settings = clean_settings(request.get_json(silent=True))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    conn = get_pam_db_connection()
    try:
        if not _schema(conn)[2]:
            return jsonify({'error': 'settings table missing (scripts.init_pam_spectrogram_presets)'}), 503
        conn.execute(text("""
            INSERT INTO pam_spectrogram_user_settings (user_id, settings, updated_at)
            VALUES (:u, CAST(:s AS jsonb), now())
            ON CONFLICT (user_id) DO UPDATE SET settings = EXCLUDED.settings, updated_at = now()
        """), {'u': current_user.id, 's': json.dumps(settings)})
        conn.commit()
    finally:
        conn.close()
    return jsonify({'settings': settings})
