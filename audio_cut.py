# SPDX-License-Identifier: AGPL-3.0-only
"""Server-side audio processing, stage 3a: choosing and cutting verification segments.

After BirdNET has classified a file (``audio_uploads.status = 'done'``) its
detections are offered to ``segment_selection.choose_segments``: each species gets
``species.audio_verify_percent`` of its detections (at least one, rounded up), split
between random and by-benefit picks as ``pam_settings.auto_segment_priority_percent``
says. Each pick is cut from the FLAC at the file's own sample rate (no resampling),
SEGMENT_SECONDS long, written next to the manually uploaded segments and registered
like them (status 'pending', selection_method set), so it flows through the ordinary
verification queue. The quota is per batch, at least one segment per species, so a batch
is a finished upload (``batch_ready``), not whatever one cron run has classified. Only then is ``cut_at`` set, which is what allows the retention
rules (audio_retention) to delete the audio file.

Segment files are never deleted here: they stay until verified.
"""
import os
import random
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from . import audio_ingest as ai
from . import pam_settings
from .pam_segment_sampling import (_safe_species_dirname, format_sample_plan,
                                   register_sampled_segment)
from .segment_selection import choose_segments
from .verification_priorities import POSITIVE_CONSENSUS, PRIORITY_CONFIDENCE

KYIV = ZoneInfo('Europe/Kyiv')
BIRDNET_MODEL_ID = 1          # models.model_id of 'BirdNET', whatever its release
SEGMENT_SECONDS = 9.0
BATCH_QUIET_HOURS = 2         # no upload for this long: the batch is complete
BATCH_MAX_HOURS = 24          # a never-ending upload is cut at least this often
SEGMENT_SHIFT_S = 0.0         # the manual cutter's default: the clip starts at the detection

_CANDIDATES = text("""
    SELECT d.detection_id, d.recording_id, d.species_id, s.scientific_name AS species_name,
           (s.redbook2021 IS NOT NULL) AS is_redbook, r.filename AS rec_filename,
           r.location_id, l.location_name, r.datetime_start, d.start_s, d.end_s,
           d.confidence, u.stored_name,
           (SELECT array_agg(li.institution_id ORDER BY li.institution_id)
              FROM location_institutions li WHERE li.location_id = r.location_id) AS institution_ids
    FROM audio_uploads u
    JOIN recordings r ON r.recording_id = u.recording_id
    JOIN locations l ON l.location_id = r.location_id
    JOIN detections d ON d.recording_id = r.recording_id
    JOIN species s ON s.species_id = d.species_id
    WHERE u.status = 'done' AND u.cut_at IS NULL AND u.deleted_at IS NULL
      AND d.confidence >= s.audio_min_confidence
      AND NOT EXISTS (SELECT 1 FROM segments sg WHERE sg.detection_id = d.detection_id
                      AND sg.model_id = :model)
""")

# Segments that already cover a species / place / month (as verification_priorities counts them).
_HISTORY = text(f"""
    SELECT seg.species_id, r.datetime_start, d.start_s, seg.recorded_date, r.location_id,
           (SELECT array_agg(li.institution_id) FROM location_institutions li
             WHERE li.location_id = r.location_id) AS institution_ids
    FROM segments seg
    LEFT JOIN recordings r ON r.recording_id = seg.recording_id
    LEFT JOIN detections d ON d.detection_id = seg.detection_id
    WHERE (seg.status = 'completed' AND seg.verification_count >= 2 AND {POSITIVE_CONSENSUS})
       OR (seg.status = 'pending' AND seg.confidence_level >= :plausible)
""")


def _month(started, start_s, recorded_date):
    """Month of the sound in Kyiv time, as the priorities count it."""
    if started is not None:
        return (started + timedelta(seconds=start_s or 0)).astimezone(KYIV).month
    return recorded_date.month if recorded_date else None


def history_rows(conn):
    """[{species_id, recorded_month, institution_ids}] for prioritize_candidates."""
    grouped = {}
    for r in conn.execute(_HISTORY, {'plausible': PRIORITY_CONFIDENCE}).mappings():
        key = (r['species_id'], _month(r['datetime_start'], r['start_s'], r['recorded_date']))
        grouped.setdefault(key, set()).update(i for i in (r['institution_ids'] or ()) if i is not None)
    return [{'species_id': sp, 'recorded_month': month, 'institution_ids': sorted(inst)}
            for (sp, month), inst in grouped.items()]


def segment_root(app):
    path = app.config.get('PAM_UPLOAD_PATH')
    if not path:
        path = os.path.join(ai.audio_root(app), 'segments')
    return path


def batch_ready(app, conn):
    """True when the classified files may be cut: the upload has ended, or has gone on for
    a day, or the disk is filling up (only cut files can be replaced early)."""
    row = conn.execute(text("""
        SELECT count(*) FILTER (WHERE status = 'done' AND cut_at IS NULL AND deleted_at IS NULL) > 0,
               count(*) FILTER (WHERE status IN ('queued', 'processing')) = 0
                   AND max(uploaded_at) < now() - make_interval(hours => :quiet),
               min(finished_at) FILTER (WHERE status = 'done' AND cut_at IS NULL AND deleted_at IS NULL)
                   < now() - make_interval(hours => :longest)
        FROM audio_uploads"""), {'quiet': BATCH_QUIET_HOURS, 'longest': BATCH_MAX_HOURS}).one()
    if not row[0]:
        return False
    if row[1] or row[2]:
        return True
    return ai.free_bytes(ai.inbox_dir(app)) < 2 * pam_settings.audio_min_free_gb(conn) * ai.GB


def cut_flac(src, start_s, duration_s, dest):
    """Write ``duration_s`` seconds of ``src`` from ``start_s`` as a FLAC, same rate and depth."""
    import soundfile as sf
    with sf.SoundFile(src) as f:
        rate = f.samplerate
        f.seek(min(int(max(start_s, 0.0) * rate), f.frames))
        dtype = 'int16' if f.subtype == 'PCM_16' else 'int32'
        data = f.read(int(duration_s * rate), dtype=dtype)
        subtype = f.subtype
    if len(data) == 0:
        raise ValueError('the window lies outside the recording')
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + '.part'
    sf.write(tmp, data, rate, format='FLAC', subtype=subtype)
    os.replace(tmp, dest)


def plan(conn, rng=None):
    """Chosen detections of every classified, not yet cut file: [(plan row, method, stored_name)]."""
    candidates = [dict(r) for r in conn.execute(_CANDIDATES, {'model': BIRDNET_MODEL_ID}).mappings()]
    if not candidates:
        return []
    for c in candidates:
        c['recorded_month'] = _month(c['datetime_start'], c['start_s'], None)
    species_ids = {c['species_id'] for c in candidates}
    percent = {r[0]: float(r[1]) for r in conn.execute(text(
        'SELECT species_id, audio_verify_percent FROM species WHERE species_id = ANY(:i)'),
        {'i': list(species_ids)})}
    history = history_rows(conn)
    chosen = choose_segments(candidates, history, percent,
                             priority_percent=pam_settings.auto_priority_percent(conn), rng=rng)
    method = {c['detection_id']: c['selection_method'] for c in chosen}
    stored = {c['detection_id']: c['stored_name'] for c in chosen}
    rows = format_sample_plan(chosen, BIRDNET_MODEL_ID)
    return [(row, method[row['detection_id']], stored[row['detection_id']]) for row in rows]


def cut_pending(app, conn, log=print, rng=None):
    """Select and cut for every classified file not cut yet. Returns {'cut', 'failed', 'files'}."""
    summary = {'cut': 0, 'failed': 0, 'files': 0}
    pending = [r[0] for r in conn.execute(text(
        "SELECT id FROM audio_uploads WHERE status = 'done' AND cut_at IS NULL "
        "AND deleted_at IS NULL ORDER BY id"))]
    if not pending:
        return summary
    inbox, root = ai.inbox_dir(app), segment_root(app)
    per_recording, errors = {}, {}
    for row, method, stored_name in plan(conn, rng):
        src = os.path.join(inbox, stored_name)
        dest = os.path.join(root, _safe_species_dirname(row['species_name']), row['segment_filename'])
        if os.path.exists(dest):                          # another segment's file: never touch it
            summary['failed'] += 1
            errors[row['recording_id']] = 'segment file name is taken'
            log(f"segment {row['segment_filename']} skipped: the file already exists")
            continue
        try:
            cut_flac(src, (row['start_s'] or 0) + SEGMENT_SHIFT_S, SEGMENT_SECONDS, dest)
            segment_id = register_sampled_segment(
                conn, species_id=row['species_id'], detection_id=row['detection_id'],
                recording_id=row['recording_id'], segment_filename=row['segment_filename'],
                confidence=row['confidence'], location_name=row['location_name'],
                recorded_date=row['recorded_date'], recorded_time=row['recorded_time'],
                file_path=dest, model_id=BIRDNET_MODEL_ID, selection_method=method)
            if segment_id is None:                       # already registered: drop the copy
                os.remove(dest)
            else:
                conn.commit()
                per_recording[row['recording_id']] = per_recording.get(row['recording_id'], 0) + 1
                summary['cut'] += 1
        except Exception as exc:                          # one bad clip must not stop the rest
            conn.rollback()
            summary['failed'] += 1
            errors[row['recording_id']] = str(exc)
            log(f"segment {row['segment_filename']} failed: {exc}")
            if os.path.exists(dest):
                os.remove(dest)
    # Nothing at all could be cut (disk, rights, missing library): keep the audio, try again
    # next time. If only some clips failed, close the files with a note: a retry would draw a
    # new quota from the remaining detections each time and pile up segments.
    if errors and not summary['cut']:
        conn.commit()
        return summary
    for upload_id, rec in conn.execute(text(
            "SELECT id, recording_id FROM audio_uploads WHERE id = ANY(:i)"), {'i': pending}).fetchall():
        note = f'a segment was not cut: {errors[rec]}'[:500] if rec in errors else None
        conn.execute(text('UPDATE audio_uploads SET cut_at = now(), segments_cut = :n, error = :e WHERE id = :i'),
                     {'n': per_recording.get(rec, 0), 'e': note, 'i': upload_id})
        summary['files'] += 1
    conn.commit()
    return summary
