# SPDX-License-Identifier: AGPL-3.0-only
"""Routes for custom spectrograms on the verification page (2026-12-17).

* ``/audio/spectrograms/<id>/view``: a spectrogram of one segment with frequency
  bands, colour map, cleaning and contrast chosen by the verifier, rendered on
  the fly (``spectro_view.render_view``), never stored. The default image keeps
  its own cached route (``routes.serve_spectrogram_image``).
* ``/api/pam/spectrogram-presets``: band presets. Every PAM verifier reads the
  list; only an admin saves or deletes a preset.
"""
import json
import os

from flask import Response, abort, current_app, g, jsonify, request
from flask_login import current_user, login_required
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from app.utils.decorators import role_required

from . import pam_bp
from . import access as pam_access
from . import spectro_view as sv
from .routes import _confine_to_pam_base, _segment_access_sql
from .utils import get_pam_db_connection

# Longer files are refused: verification segments are 3 s or 10 s.
MAX_VIEW_SECONDS = 120
PRESET_NAME_MAX = 80


def _is_admin():
    return current_user.is_authenticated and current_user.has_role('admin')


def _segment_path_for_user(conn, segment_id):
    """file_path of a segment the current user may verify, or None.

    Same rule as the verification queue: the module's location access plus the
    species' ``required_role`` (bats are admin-only).
    """
    acc_sql, params = _segment_access_sql('seg')
    params = {**params, 'segment_id': segment_id, 'is_admin': _is_admin(),
              'roles': pam_access.role_names(current_user)}
    row = conn.execute(text(f"""
        SELECT seg.file_path
        FROM segments seg
        JOIN species s ON s.species_id = seg.species_id
        WHERE seg.id = :segment_id AND {acc_sql}
          AND (:is_admin OR s.required_role IS NULL OR s.required_role = ANY(:roles))
    """), params).fetchone()
    return row[0] if row else None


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
        path = _segment_path_for_user(conn, segment_id)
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

def _preset_payload(row, lang_code):
    name = (row.name_en or row.name_uk) if lang_code == 'en' else row.name_uk
    bands = row.bands if isinstance(row.bands, list) else json.loads(row.bands)
    return {'id': row.id, 'name': name, 'name_uk': row.name_uk, 'name_en': row.name_en,
            'bands': bands}


def list_presets(conn, lang_code):
    """Presets in display order, or None when the table does not exist yet."""
    exists = conn.execute(text("SELECT to_regclass('public.pam_spectrogram_presets') IS NOT NULL")).scalar()
    if not exists:
        return None
    rows = conn.execute(text("""
        SELECT id, name_uk, name_en, bands FROM pam_spectrogram_presets
        ORDER BY sort_order, name_uk
    """)).fetchall()
    return [_preset_payload(r, lang_code) for r in rows]


@pam_bp.route('/<lang_code>/api/pam/spectrogram-presets', methods=['GET'])
@login_required
@role_required('pam_verifier')
def api_spectrogram_presets(lang_code):
    conn = get_pam_db_connection()
    try:
        presets = list_presets(conn, lang_code)
    finally:
        conn.close()
    return jsonify({'available': presets is not None, 'presets': presets or [],
                    'can_edit': _is_admin()})


@pam_bp.route('/<lang_code>/api/pam/spectrogram-presets', methods=['POST'])
@login_required
@role_required('admin')
def api_spectrogram_preset_create(lang_code):
    data = request.get_json(silent=True) or {}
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
        if list_presets(conn, lang_code) is None:
            return jsonify({'error': 'presets table missing (scripts.init_pam_spectrogram_presets)'}), 503
        try:
            row = conn.execute(text("""
                INSERT INTO pam_spectrogram_presets (name_uk, name_en, bands, sort_order, created_by)
                VALUES (:name_uk, :name_en, CAST(:bands AS jsonb),
                        COALESCE((SELECT MAX(sort_order) FROM pam_spectrogram_presets), 0) + 10,
                        :created_by)
                RETURNING id, name_uk, name_en, bands
            """), {'name_uk': name_uk, 'name_en': name_en,
                   'bands': json.dumps(sv.preset_bands_json(bands)),
                   'created_by': current_user.username}).fetchone()
            conn.commit()
        except IntegrityError:
            conn.rollback()
            return jsonify({'error': 'a preset with this name already exists'}), 409
        return jsonify({'preset': _preset_payload(row, lang_code)}), 201
    finally:
        conn.close()


@pam_bp.route('/<lang_code>/api/pam/spectrogram-presets/<int:preset_id>', methods=['DELETE'])
@login_required
@role_required('admin')
def api_spectrogram_preset_delete(lang_code, preset_id):
    conn = get_pam_db_connection()
    try:
        try:
            deleted = conn.execute(text("DELETE FROM pam_spectrogram_presets WHERE id = :id"),
                                   {'id': preset_id}).rowcount
            conn.commit()
        except ProgrammingError:
            conn.rollback()
            return jsonify({'error': 'presets table missing'}), 503
    finally:
        conn.close()
    if not deleted:
        abort(404)
    return jsonify({'deleted': preset_id})
