# SPDX-License-Identifier: AGPL-3.0-only
"""Classifier releases behind ``detections.confidence`` (migration 0022).

``confidence`` holds the current score, ``classifier_id`` the release that gave it. A newer
release replaces the score of a detection it finds again and the old score moves to
``detection_score_history``; detections it does not find stay as they are. Scores of an
older release never replace those of a newer one.
"""
import csv
import os
import re
from functools import lru_cache

from sqlalchemy import text

LEGACY = ('BirdNET', '2.4', '')          # result files that do not say what made them
IMPORT_DEFAULT = ('BirdNET', '3.0', '3.0.0')  # the import page's choice for such files; scripts keep LEGACY
STEM_SQL = r"regexp_replace(filename, '\.[A-Za-z0-9]+$', '')"      # = index uq_recordings_stem
_CHUNK = 500


@lru_cache(maxsize=1)
def renamed_species():
    """[(usual name, BirdNET 3.0 name, BirdNET 3.0 English name)]"""
    path = os.path.join(os.path.dirname(__file__), 'data', 'birdnet_3_renamed_species.csv')
    with open(path, encoding='utf-8') as f:
        return [(r['usual_name'], r['birdnet_3_name'], r['birdnet_3_common_name']) for r in csv.DictReader(f)]


@lru_cache(maxsize=1)
def _usual():
    return {new: usual for usual, new, _common in renamed_species()}


def usual_name(scientific_name):
    """The name biomon uses for a species BirdNET 3.0 calls otherwise."""
    return _usual().get(scientific_name, scientific_name)


def _parts(version):
    return tuple(int(x) for x in re.findall(r'\d+', version or ''))


def parse_model(label):
    """'BirdNET 3.0' -> ('BirdNET', '3.0'); 'FrogNET_v.3_26052025' -> ('FrogNET', '3')."""
    m = re.fullmatch(r'(.*?[^\s_])[\s_]+(?:v\.?)?(\d+(?:\.\d+)*)(?:_.*)?', (label or '').strip(), re.I)
    return (m.group(1)[:60], m.group(2)[:20]) if m else ((label or '').strip()[:60], '')


def get_or_create(conn, name, model_version='', analyzer_version=''):
    key = {'n': name[:60], 'm': (model_version or '')[:20], 'a': (analyzer_version or '')[:20]}
    find = text('SELECT classifier_id FROM classifiers '
                'WHERE name = :n AND model_version = :m AND analyzer_version = :a')
    found = conn.execute(find, key).scalar()
    if found is None:
        conn.execute(text('INSERT INTO classifiers (name, model_version, analyzer_version) '
                          'VALUES (:n, :m, :a) ON CONFLICT DO NOTHING'), key)
        found = conn.execute(find, key).scalar()
    return found


def replaceable(conn, classifier_id):
    """Classifiers whose scores ``classifier_id`` may replace: other models, and older releases
    of the same model."""
    rows = conn.execute(text('SELECT classifier_id, name, model_version, analyzer_version '
                             'FROM classifiers')).fetchall()
    rank = {r[0]: (_parts(r[2]), _parts(r[3])) for r in rows}
    name = {r[0]: r[1] for r in rows}
    return [i for i in rank if i != classifier_id
            and (name[i] != name[classifier_id] or rank[i] < rank[classifier_id])]


def list_classifiers(conn):
    """[{'id', 'name', 'analyzer', 'default'}], newest first, for the import form."""
    rows = conn.execute(text('SELECT classifier_id, name, model_version, analyzer_version FROM classifiers'))
    rows = sorted(rows, key=lambda r: (r[1] == 'BirdNET', _parts(r[2]), _parts(r[3])), reverse=True)
    return [{'id': r[0], 'name': f'{r[1]} {r[2]}'.strip(), 'analyzer': r[3],
             'default': tuple(r[1:4]) == IMPORT_DEFAULT} for r in rows]


def upsert_recording(conn, *, filename, location_id, started, duration_min, classifier_id=None):
    """Add the recording or update the one of the same name, whatever its extension.
    ``classifier_id``: the BirdNET release that has now been run on it. Returns (id, inserted)."""
    older = replaceable(conn, classifier_id) if classifier_id else []
    return tuple(conn.execute(text(f"""
        INSERT INTO recordings (filename, location_id, datetime_start, duration_minutes, classifier_id)
        VALUES (:fn, :loc, :dt, :dur, CAST(:c AS smallint))
        ON CONFLICT ({STEM_SQL}) DO UPDATE
            SET location_id = EXCLUDED.location_id,
                datetime_start = COALESCE(EXCLUDED.datetime_start, recordings.datetime_start),
                duration_minutes = EXCLUDED.duration_minutes,
                classifier_id = CASE WHEN recordings.classifier_id IS NULL
                                       OR recordings.classifier_id = ANY(CAST(:older AS smallint[]))
                                     THEN COALESCE(EXCLUDED.classifier_id, recordings.classifier_id)
                                     ELSE recordings.classifier_id END
        RETURNING recording_id, (xmax = 0) AS was_inserted"""),
        {'fn': filename, 'loc': location_id, 'dt': started, 'dur': duration_min,
         'c': classifier_id, 'older': older}).fetchone())


def upsert_detections(conn, scores, classifier_id):
    """Write {(recording_id, species_id, start_s, end_s): confidence} as ``classifier_id``'s.

    Returns {'new', 'updated', 'kept_newer'}."""
    older = replaceable(conn, classifier_id)
    out = {'new': 0, 'updated': 0, 'kept_newer': 0}
    items = list(scores.items())
    for i in range(0, len(items), _CHUNK):
        chunk = items[i:i + _CHUNK]
        params = {'c': classifier_id, 'older': older,
                  'r': [k[0] for k, _v in chunk], 's': [k[1] for k, _v in chunk],
                  'a': [float(k[2]) for k, _v in chunk], 'b': [float(k[3]) for k, _v in chunk],
                  'v': [v for _k, v in chunk]}
        incoming = ('unnest(CAST(:r AS int[]), CAST(:s AS int[]), CAST(:a AS real[]), CAST(:b AS real[]), '
                    'CAST(:v AS real[])) AS n(recording_id, species_id, start_s, end_s, confidence)')
        if older:
            conn.execute(text(f"""
                INSERT INTO detection_score_history (detection_id, classifier_id, confidence)
                SELECT d.detection_id, d.classifier_id, d.confidence FROM {incoming}
                JOIN detections d USING (recording_id, species_id, start_s, end_s)
                WHERE d.confidence IS NOT NULL AND d.classifier_id = ANY(CAST(:older AS smallint[]))
                ON CONFLICT (detection_id, classifier_id) DO UPDATE SET confidence = EXCLUDED.confidence"""),
                params)
        rows = conn.execute(text(f"""
            INSERT INTO detections AS d (recording_id, species_id, start_s, end_s, confidence, classifier_id)
            SELECT n.recording_id, n.species_id, n.start_s, n.end_s, n.confidence, CAST(:c AS smallint)
            FROM {incoming}
            ON CONFLICT (recording_id, species_id, start_s, end_s) DO UPDATE
                SET confidence = EXCLUDED.confidence, classifier_id = EXCLUDED.classifier_id
                WHERE d.confidence IS NULL OR d.classifier_id IS NULL OR d.classifier_id = EXCLUDED.classifier_id
                   OR d.classifier_id = ANY(CAST(:older AS smallint[]))
            RETURNING (xmax = 0) AS was_inserted"""), params).fetchall()
        new = sum(1 for r in rows if r.was_inserted)
        out['new'] += new
        out['updated'] += len(rows) - new
        out['kept_newer'] += len(chunk) - len(rows)
    return out
