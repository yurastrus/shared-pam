# SPDX-License-Identifier: AGPL-3.0-only
"""Server-side audio processing, stage 2: BirdNET over the queued files.

``run_once`` takes queued files in batches, runs BirdNET on them (a separate
Python with the ``birdnet-analyzer`` package, ``PAM_BIRDNET_PYTHON``), and writes:

* a ``recordings`` row for every file, also when BirdNET found nothing (the
  row is the record of effort),
* ``detections`` at or above the species' ``audio_min_confidence``,
* a random share (``audio_below_threshold_percent``) of the detections below it
  into ``audio_below_threshold_detections``, so the threshold can be checked later.

BirdNET runs at its defaults except the species list (``data/birdnet_species_list.txt``)
and the confidence floor. The floor is 0.1 while below-threshold sampling is on, else
the lowest species threshold: the cut itself is made here, per species.

Only one worker runs (own lock) and none while the DeepFaune batch runs (its flock),
so the two never compete for the 4 CPU cores.
"""
import csv
import glob
import io
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime

from sqlalchemy import text

from . import audio_ingest as ai
from . import pam_settings

try:                       # Linux server; the lock is skipped where fcntl is missing
    import fcntl
except ImportError:        # pragma: no cover
    fcntl = None

SPECIES_LIST = os.path.join(os.path.dirname(__file__), 'data', 'birdnet_species_list.txt')
DEEPFAUNE_LOCK = '/tmp/biomon-ai-batch.lock'
BATCH_FILES = 24           # one BirdNET start costs ~6 s; 24 files of 5 min take ~25 s
MAX_ATTEMPTS = 3
DEFAULT_THRESHOLD = 0.9    # species.audio_min_confidence for a species not in the table yet
FLOOR_WITH_SAMPLING = 0.1
_INSERT_CHUNK = 2000


class BirdnetFailed(Exception):
    pass


# ── locks ────────────────────────────────────────────────────────────────────

class _Lock:
    def __init__(self, path):
        self.path, self.fh = path, None

    def acquire(self):
        if fcntl is None:
            return True
        try:
            self.fh = open(self.path, 'a+')
        except OSError:
            return False
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.fh.close()
            self.fh = None
            return False

    def release(self):
        if self.fh is not None:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


# ── BirdNET ──────────────────────────────────────────────────────────────────

def parse_combined_csv(path):
    """[(file basename, start_s, end_s, scientific, common, confidence)] from BirdNET's table."""
    rows = []
    with open(path, 'r', encoding='utf-8', newline='') as f:
        for r in csv.DictReader(f):
            try:
                name = os.path.basename((r.get('File') or '').replace('\\', '/'))
                rows.append((name, float(r['Start (s)']), float(r['End (s)']),
                             (r['Scientific name'] or '').strip(), (r['Common name'] or '').strip(),
                             float(r['Confidence'])))
            except (KeyError, TypeError, ValueError):
                continue
    return [r for r in rows if r[0] and r[3]]


def run_birdnet(app, input_dir, out_dir, floor):
    """Run BirdNET over ``input_dir``; returns the parsed detections. Raises BirdnetFailed."""
    python = app.config.get('PAM_BIRDNET_PYTHON') or sys.executable
    cmd = [python, '-m', 'birdnet_analyzer.analyze', input_dir, '-o', out_dir,
           '--birdnet', '2.4', '--slist', app.config.get('PAM_BIRDNET_SPECIES_LIST') or SPECIES_LIST,
           '--min_conf', f'{floor:g}', '--rtype', 'csv',
           '--n_workers', str(app.config.get('PAM_BIRDNET_WORKERS', 2)), '--quiet']
    nice = ['nice', '-n', '10'] if os.name == 'posix' else []
    proc = subprocess.run(nice + cmd, capture_output=True, text=True,
                          timeout=app.config.get('PAM_BIRDNET_TIMEOUT_S', 3600))
    if proc.returncode != 0:
        raise BirdnetFailed((proc.stderr or proc.stdout or 'BirdNET exited with an error')[-800:])
    table = os.path.join(out_dir, 'BirdNET_CombinedTable.csv')
    if not os.path.exists(table):
        found = glob.glob(os.path.join(out_dir, '**', '*CombinedTable*.csv'), recursive=True)
        if not found:
            return []             # no detections at all: BirdNET writes no table
        table = found[0]
    return parse_combined_csv(table)


# ── database ─────────────────────────────────────────────────────────────────

def claim_batch(conn, limit, exclude=()):
    """Queued files, marked 'processing'. Several workers would not collide (SKIP LOCKED).

    ``exclude``: ids this run already handled, so a file that failed is not
    retried in the same run (its attempts would be used up at once).
    """
    rows = conn.execute(text("""
        UPDATE audio_uploads SET status = 'processing', started_at = now(), error = NULL
        WHERE id IN (SELECT id FROM audio_uploads WHERE status = 'queued' AND id <> ALL(:ex)
                     ORDER BY id LIMIT :n FOR UPDATE SKIP LOCKED)
        RETURNING id, original_name, stored_name, location_id, recorded_at, duration_s"""),
        {'n': limit, 'ex': list(exclude)}).fetchall()
    return [dict(r._mapping) for r in sorted(rows, key=lambda r: r[0])]


def release_stale(conn, minutes=240):
    """Files left 'processing' by a worker that died go back to the queue.

    It counts as an attempt: a file that kills the worker must not come back forever."""
    return conn.execute(text("""
        UPDATE audio_uploads SET attempts = attempts + 1, error = 'the worker stopped midway',
            status = CASE WHEN attempts + 1 >= :max THEN 'failed' ELSE 'queued' END
        WHERE status = 'processing' AND started_at < now() - make_interval(mins => :m)"""),
        {'m': minutes, 'max': MAX_ATTEMPTS}).rowcount


def thresholds(conn):
    """{scientific_name: audio_min_confidence} for every species."""
    return {r[0]: float(r[1]) for r in conn.execute(text(
        'SELECT scientific_name, audio_min_confidence FROM species'))}


def _resolve_species(conn, rows):
    names = {}
    for r in rows:
        names.setdefault(r[3], r[4])
    if not names:
        return {}
    conn.execute(text("""
        INSERT INTO species (scientific_name, common_name_en) VALUES (:s, :c)
        ON CONFLICT (scientific_name) DO UPDATE
            SET common_name_en = COALESCE(species.common_name_en, EXCLUDED.common_name_en)"""),
        [{'s': s, 'c': c or None} for s, c in names.items()])
    return {r[0]: (r[1], float(r[2])) for r in conn.execute(text(
        'SELECT scientific_name, species_id, audio_min_confidence FROM species '
        'WHERE scientific_name = ANY(:n)'), {'n': list(names)})}


def store_result(conn, upload, rows, below_percent):
    """Write one file's recording and detections. Returns (stored, below_stored, recording_id)."""
    recording_id = conn.execute(text("""
        INSERT INTO recordings (filename, location_id, datetime_start, duration_minutes)
        VALUES (:fn, :loc, :dt, :dur)
        ON CONFLICT (filename) DO UPDATE
            SET location_id = EXCLUDED.location_id,
                datetime_start = COALESCE(EXCLUDED.datetime_start, recordings.datetime_start),
                duration_minutes = EXCLUDED.duration_minutes
        RETURNING recording_id"""),
        {'fn': upload['original_name'], 'loc': upload['location_id'],
         'dt': upload['recorded_at'], 'dur': round((upload['duration_s'] or 300) / 60, 3)}).scalar()

    species = _resolve_species(conn, rows)
    kept, below = {}, {}
    for _f, start, end, sci, _common, conf in rows:
        sp_id, thr = species[sci]
        key = (recording_id, sp_id, start, end)
        if conf >= thr:
            kept[key] = conf
        elif below_percent > 0:
            # a fixed draw per detection: re-running a file picks the same ones
            if random.Random(f'{recording_id}:{sp_id}:{start}').random() * 100 < below_percent:
                below[key] = conf

    def insert(table, items, update):
        data = [{'r': k[0], 's': k[1], 'a': k[2], 'b': k[3], 'c': v} for k, v in items.items()]
        for i in range(0, len(data), _INSERT_CHUNK):
            conn.execute(text(f"""
                INSERT INTO {table} (recording_id, species_id, start_s, end_s, confidence)
                VALUES (:r, :s, :a, :b, :c)
                ON CONFLICT (recording_id, species_id, start_s, end_s) {update}"""),
                data[i:i + _INSERT_CHUNK])
    insert('detections', kept, 'DO UPDATE SET confidence = EXCLUDED.confidence')
    insert('audio_below_threshold_detections', below, 'DO NOTHING')
    return len(kept), len(below), recording_id


def _mark_done(conn, upload, stored, below, recording_id):
    conn.execute(text("""
        UPDATE audio_uploads SET status = 'done', finished_at = now(), recording_id = :r,
            detections_stored = :s, detections_below_stored = :b, error = NULL
        WHERE id = :i"""), {'r': recording_id, 's': stored, 'b': below, 'i': upload['id']})


def _mark_failed(conn, upload, message):
    conn.execute(text("""
        UPDATE audio_uploads SET attempts = attempts + 1, error = :e,
            status = CASE WHEN attempts + 1 >= :m THEN 'failed' ELSE 'queued' END
        WHERE id = :i"""), {'e': message[:500], 'm': MAX_ATTEMPTS, 'i': upload['id']})


# ── the loop ─────────────────────────────────────────────────────────────────

def _link(src, dst):
    """Make ``src`` visible at ``dst`` without copying: symlink, else hard link, else copy."""
    try:
        os.symlink(src, dst)
    except OSError:                       # Windows without the symlink right
        try:
            os.link(src, dst)
        except OSError:
            shutil.copyfile(src, dst)


def _classify(app, conn, uploads, runner, floor, below_percent, log):
    """One BirdNET run over ``uploads``; on failure of a batch retry each file alone."""
    inbox = ai.inbox_dir(app)
    work = tempfile.mkdtemp(prefix='birdnet_', dir=ai.audio_root(app))
    try:
        in_dir, out_dir = os.path.join(work, 'in'), os.path.join(work, 'out')
        os.makedirs(in_dir)
        os.makedirs(out_dir)
        present = []
        for u in uploads:
            src = os.path.join(inbox, u['stored_name'])
            if not os.path.exists(src):
                _mark_failed(conn, u, 'file is missing from the inbox')
                conn.commit()
                continue
            _link(src, os.path.join(in_dir, u['stored_name']))
            present.append(u)
        if not present:
            return 0, 0
        try:
            detections = runner(app, in_dir, out_dir, floor)
            strangers = {d[0] for d in detections} - {u['stored_name'] for u in present}
            if strangers:      # else its detections would be lost and the file saved as silent
                raise BirdnetFailed(f'BirdNET reported unknown files: {sorted(strangers)[:3]}')
        except (BirdnetFailed, subprocess.TimeoutExpired, OSError) as exc:
            if len(present) > 1:
                log(f'batch of {len(present)} failed ({str(exc)[:120]}); trying files one by one')
                done = failed = 0
                for u in present:
                    d, f = _classify(app, conn, [u], runner, floor, below_percent, log)
                    done, failed = done + d, failed + f
                return done, failed
            _mark_failed(conn, present[0], str(exc))
            conn.commit()
            return 0, 1
        by_file = {}
        for row in detections:
            by_file.setdefault(row[0], []).append(row)
        done = failed = 0
        for u in present:
            try:
                stored, below, rec = store_result(conn, u, by_file.get(u['stored_name'], []), below_percent)
                _mark_done(conn, u, stored, below, rec)
                conn.commit()
                done += 1
                log(f"{u['original_name']}: {stored} detections, {below} below the threshold kept")
            except Exception as exc:       # one bad file must not stop the rest
                conn.rollback()
                _mark_failed(conn, u, f'saving the result failed: {exc}')
                conn.commit()
                failed += 1
        return done, failed
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_once(app, conn, max_files=None, runner=run_birdnet, log=print, use_locks=True, cut_now=False):
    """Process the queue until it is empty (or ``max_files``). Returns a summary dict.

    ``cut_now``: cut segments without waiting for the upload batch to finish."""
    summary = {'done': 0, 'failed': 0, 'skipped_reason': None}
    handled = set()
    root = ai.audio_root(app)
    os.makedirs(root, exist_ok=True)
    own = _Lock(os.path.join(root, 'worker.lock'))
    deepfaune = _Lock(app.config.get('PAM_DEEPFAUNE_LOCK', DEEPFAUNE_LOCK))
    if use_locks and not own.acquire():
        summary['skipped_reason'] = 'another worker is running'
        return summary
    try:
        # Holding the lock means no other worker is alive, so nothing can be in progress.
        released = release_stale(conn, 0) if use_locks and fcntl else release_stale(conn)
        conn.commit()
        if released:
            log(f'{released} stale file(s) back in the queue')
        while max_files is None or summary['done'] + summary['failed'] < max_files:
            if use_locks and not deepfaune.acquire():
                summary['skipped_reason'] = 'DeepFaune is running'
                break
            try:
                below_percent = pam_settings.audio_below_sample_percent(conn)
                limit = BATCH_FILES if max_files is None else min(
                    BATCH_FILES, max_files - summary['done'] - summary['failed'])
                batch = claim_batch(conn, limit, handled)
                conn.commit()
                if not batch:
                    break
                handled.update(u['id'] for u in batch)
                floor = FLOOR_WITH_SAMPLING if below_percent > 0 else min(
                    [DEFAULT_THRESHOLD] + list(thresholds(conn).values()))
                conn.commit()      # BirdNET may run for minutes; an idle transaction is killed after 5
                t0 = time.monotonic()
                done, failed = _classify(app, conn, batch, runner, floor, below_percent, log)
                summary['done'] += done
                summary['failed'] += failed
                log(f'batch of {len(batch)}: {done} done, {failed} failed, {time.monotonic() - t0:.0f} s')
            finally:
                if use_locks:
                    deepfaune.release()
        # Cutting and retention need no BirdNET and little CPU: every run, even when
        # DeepFaune held the classification back.
        from . import audio_cut, audio_retention
        if cut_now or audio_cut.batch_ready(app, conn):
            summary['cut'] = audio_cut.cut_pending(app, conn, log)
        else:
            summary['cut'] = {'cut': 0, 'failed': 0, 'files': 0}
        conn.commit()
        summary['retention'] = audio_retention.cleanup(app, conn, log)
        if summary['cut']['cut'] or summary['cut']['failed']:
            log(f"segments: {summary['cut']['cut']} cut, {summary['cut']['failed']} failed "
                f"({summary['cut']['files']} file(s) closed)")
    finally:
        if use_locks:
            own.release()
    return summary
