# SPDX-License-Identifier: AGPL-3.0-only
"""Server-side audio processing, stage 3a: choosing and cutting verification segments.

A stream: after every BirdNET run the files it classified (``audio_uploads.status = 'done'``)
are cut and closed, whatever else is still queued or arriving. ``segment_rates`` decides by a
random number which detections become segments. Each is cut from the FLAC at the file's own
sample rate (no resampling) with 3 s of context on each side, written next to the manually uploaded
segments and registered like them (status 'pending', selection_method 'random',
selection_probability = its threshold), so it flows through the ordinary verification queue.
Only then is ``cut_at`` set, which is what allows the retention rules (audio_retention) to
delete the audio file.

Segment files are never deleted here: they stay until verified.
"""
import os
import random
from zoneinfo import ZoneInfo

from sqlalchemy import text

from . import audio_ingest as ai
from . import segment_rates
from .pam_segment_sampling import (_safe_species_dirname, format_sample_plan,
                                   register_sampled_segment)
from .segment_selection import RANDOM

KYIV = ZoneInfo('Europe/Kyiv')
BIRDNET_MODEL_ID = 1          # models.model_id of 'BirdNET', whatever its release
DETECTION_SECONDS = 3.0
CONTEXT_SECONDS = 3.0         # kept before and after the detection, as far as the recording reaches
CHUNK_FILES = 200             # thresholds are recomputed at least this often (a backlog after a pause)

_CANDIDATES = text("""
    SELECT d.detection_id, d.recording_id, d.species_id, s.scientific_name AS species_name,
           r.filename AS rec_filename, r.location_id, l.location_name, r.datetime_start,
           d.start_s, d.end_s, d.confidence
    FROM audio_uploads u
    JOIN recordings r ON r.recording_id = u.recording_id
    JOIN locations l ON l.location_id = r.location_id
    JOIN detections d ON d.recording_id = r.recording_id
    JOIN species s ON s.species_id = d.species_id
    WHERE u.id = ANY(:ids) AND d.confidence >= s.audio_min_confidence
      AND NOT EXISTS (SELECT 1 FROM segments sg WHERE sg.detection_id = d.detection_id
                      AND sg.model_id = :model)
    ORDER BY d.detection_id
""")


def segment_root(app):
    path = app.config.get('PAM_UPLOAD_PATH')
    if not path:
        path = os.path.join(ai.audio_root(app), 'segments')
    return path


def clip_window(start_s):
    """(clip start in the recording, clip length, second of the clip where the detection begins)."""
    start_s = start_s or 0.0
    begin = max(0.0, start_s - CONTEXT_SECONDS)
    return begin, start_s + DETECTION_SECONDS + CONTEXT_SECONDS - begin, start_s - begin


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


def waiting_files(conn):
    """Classified, not yet cut: [((location, month of recording), [(id, recording_id, stored_name)])],
    in the order of arrival, at most CHUNK_FILES together."""
    groups = {}
    for r in conn.execute(text("""
            SELECT id, recording_id, stored_name, location_id, recorded_at FROM audio_uploads
            WHERE status = 'done' AND cut_at IS NULL AND deleted_at IS NULL ORDER BY id""")).mappings():
        key = (r['location_id'], r['recorded_at'].astimezone(KYIV).month)
        groups.setdefault(key, []).append((r['id'], r['recording_id'], r['stored_name']))
    return [(key, files[i:i + CHUNK_FILES]) for key, files in groups.items()
            for i in range(0, len(files), CHUNK_FILES)]


def plan(conn, location_id, month, ids, rng=None):
    """Detections drawn from these files: {recording_id: [(plan row, probability)]}."""
    candidates = [dict(r) for r in conn.execute(
        _CANDIDATES, {'model': BIRDNET_MODEL_ID, 'ids': ids}).mappings()]
    if not candidates:
        return {}
    rates = segment_rates.place(conn, location_id, month)
    chosen = segment_rates.draw(candidates, rates['probability'], rates['room'], rng)
    out = {}
    for row, c in zip(format_sample_plan(chosen, BIRDNET_MODEL_ID), chosen):
        out.setdefault(c['recording_id'], []).append((row, c['selection_probability']))
    return out


def _cut_one(conn, src, root, row, probability):
    """Cut and register one segment. Returns '' or why it was not cut."""
    dest = os.path.join(root, _safe_species_dirname(row['species_name']), row['segment_filename'])
    if os.path.exists(dest):                              # another segment's file: never touch it
        return 'segment file name is taken'
    try:
        begin, seconds, window_start = clip_window(row['start_s'])
        cut_flac(src, begin, seconds, dest)
        with conn.begin_nested():
            segment_id = register_sampled_segment(
                conn, species_id=row['species_id'], detection_id=row['detection_id'],
                recording_id=row['recording_id'], segment_filename=row['segment_filename'],
                confidence=row['confidence'], location_name=row['location_name'],
                recorded_date=row['recorded_date'], recorded_time=row['recorded_time'],
                file_path=dest, model_id=BIRDNET_MODEL_ID, selection_method=RANDOM,
                window_start_s=window_start)
            if segment_id is not None:
                conn.execute(text('UPDATE segments SET selection_probability = :p WHERE id = :i'),
                             {'p': probability, 'i': segment_id})
        if segment_id is None:                            # already registered: drop the copy
            os.remove(dest)
            return 'already registered'
        return ''
    except Exception as exc:                              # one bad clip must not stop the rest
        if os.path.exists(dest):
            os.remove(dest)
        return str(exc) or type(exc).__name__


def cut_pending(app, conn, log=print, rng=None, stuck=None):
    """Draw, cut and close every classified file. Returns {'cut', 'failed', 'files'}.

    A file and its segments are committed together, so an interrupted run never draws twice
    from the same file. ``stuck``: a set that collects places where nothing could be cut (disk,
    rights, missing library); their audio is kept, and they are left out when the set is passed again."""
    summary = {'cut': 0, 'failed': 0, 'files': 0}
    stuck = set() if stuck is None else stuck
    inbox, root = ai.inbox_dir(app), segment_root(app)
    rng = rng or random.Random()
    for key, files in waiting_files(conn):
        if key in stuck:
            continue
        drawn = plan(conn, *key, [f[0] for f in files], rng)
        cut_here, refused = 0, []
        for upload_id, recording_id, stored_name in files:
            done, errors = 0, []
            for row, probability in drawn.get(recording_id, ()):
                error = _cut_one(conn, os.path.join(inbox, stored_name), root, row, probability)
                if error:
                    errors.append(error)
                    log(f"segment {row['segment_filename']} not cut: {error}")
                else:
                    done += 1
            cut_here += done
            summary['cut'] += done
            summary['failed'] += len(errors)
            if errors and not done:
                refused.append((upload_id, errors[0]))
                continue
            _close(conn, upload_id, done, errors)
            summary['files'] += 1
        # Some clips worked: the others are bad clips, their files are closed with a note.
        # None did: something is wrong here, keep the audio and try again next time.
        if refused and not cut_here:
            stuck.add(key)
        else:
            for upload_id, error in refused:
                _close(conn, upload_id, 0, [error])
                summary['files'] += 1
    conn.commit()
    return summary


def _close(conn, upload_id, cut, errors):
    conn.execute(text('UPDATE audio_uploads SET cut_at = now(), segments_cut = :n, error = :e WHERE id = :i'),
                 {'n': cut, 'e': f'a segment was not cut: {errors[0]}'[:500] if errors else None, 'i': upload_id})
    conn.commit()
