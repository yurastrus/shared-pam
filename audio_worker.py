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

Two classifiers: BirdNET 3.0 on every file, then FrogNET (``PAM_FROGNET_MODEL``) on the
files recorded in the season of at least one frog species. ``species.audio_season_from`` /
``audio_season_to`` apply to every species, birds have the whole year. Each detection is
labelled with the classifier release (classifier_versions).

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
from zoneinfo import ZoneInfo

from sqlalchemy import text

from . import audio_ingest as ai
from . import classifier_versions as cv
from . import pam_settings

try:                       # Linux server; the lock is skipped where fcntl is missing
    import fcntl
except ImportError:        # pragma: no cover
    fcntl = None

SPECIES_LIST = os.path.join(os.path.dirname(__file__), 'data', 'birdnet_species_list.txt')
DEEPFAUNE_LOCK = '/tmp/biomon-ai-batch.lock'
BATCH_FILES = 24           # one BirdNET start costs ~6 s; 24 files of 5 min take ~25 s
MAX_ATTEMPTS = 3
BIRDNET_MODEL = '3.0'
DEFAULT_THRESHOLD = 0.9    # species.audio_min_confidence for a species not in the table yet
FLOOR_WITH_SAMPLING = 0.1
KYIV = ZoneInfo('Europe/Kyiv')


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


def analyzer_version(app):
    """Release of birdnet_analyzer the server runs, e.g. '3.0.0'. Raises BirdnetFailed."""
    python = app.config.get('PAM_BIRDNET_PYTHON') or sys.executable
    code = "from importlib.metadata import version; print(version('birdnet_analyzer'))"
    try:
        proc = subprocess.run([python, '-c', code], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BirdnetFailed(f'cannot start BirdNET: {exc}') from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise BirdnetFailed(f'birdnet_analyzer is not installed: {proc.stderr[-300:]}')
    return proc.stdout.strip()[:20]


def write_species_list(source, path):
    """The species list with the names BirdNET 3.0 uses (it skips the ones it does not know)."""
    new = {usual: f'{name}_{common}' for usual, name, common in cv.renamed_species()}
    with open(source, encoding='utf-8-sig') as f:
        lines = [new.get(x.split('_', 1)[0].strip(), x.strip()) for x in f if x.strip()]
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def run_birdnet(app, input_dir, out_dir, floor):
    """Run BirdNET over ``input_dir``; returns the parsed detections. Raises BirdnetFailed."""
    slist = os.path.join(os.path.dirname(out_dir), 'species_list.txt')
    write_species_list(app.config.get('PAM_BIRDNET_SPECIES_LIST') or SPECIES_LIST, slist)
    rows = _run_analyzer(app, input_dir, out_dir, floor, ['--birdnet', BIRDNET_MODEL, '--slist', slist])
    return [(r[0], r[1], r[2], cv.usual_name(r[3]), *r[4:]) for r in rows]


def frog_model(app):
    """Path of the FrogNET .tflite, None when the server has none."""
    path = app.config.get('PAM_FROGNET_MODEL')
    return path if path and os.path.isfile(path) else None


def frog_species(app):
    """Scientific names in the labels file beside the FrogNET model."""
    path = frog_model(app)
    if not path:
        return []
    with open(path[:-len('.tflite')] + '_Labels.txt', encoding='utf-8') as f:
        return [x.split('_', 1)[0].strip() for x in f if x.strip()]


def run_frognet(app, input_dir, out_dir, floor):
    return _run_analyzer(app, input_dir, out_dir, floor, ['--classifier', frog_model(app)])


def _run_analyzer(app, input_dir, out_dir, floor, model_args):
    python = app.config.get('PAM_BIRDNET_PYTHON') or sys.executable
    cmd = [python, '-m', 'birdnet_analyzer.analyze', input_dir, '-o', out_dir, *model_args,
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


def queued(conn):
    return conn.execute(text("SELECT EXISTS (SELECT 1 FROM audio_uploads WHERE status = 'queued')")).scalar()


def release_stale(conn, minutes=240):
    """Files left 'processing' by a worker that died go back to the queue.

    It counts as an attempt: a file that kills the worker must not come back forever."""
    return conn.execute(text("""
        UPDATE audio_uploads SET attempts = attempts + 1, error = 'the worker stopped midway',
            status = CASE WHEN attempts + 1 >= :max THEN 'failed' ELSE 'queued' END
        WHERE status = 'processing' AND started_at < now() - make_interval(mins => :m)"""),
        {'m': minutes, 'max': MAX_ATTEMPTS}).rowcount


def in_season(day, season):
    """``season``: ('MM-DD', 'MM-DD'), both days included; from > to runs over New Year."""
    if day is None or season is None:
        return True
    d, (start, end) = day.strftime('%m-%d'), season
    return start <= d <= end if start <= end else d >= start or d <= end


def _local_day(recorded_at):
    return recorded_at.astimezone(KYIV).date() if recorded_at is not None else None


def seasons(conn, names):
    return {r[0]: (r[1], r[2]) for r in conn.execute(text(
        'SELECT scientific_name, audio_season_from, audio_season_to FROM species '
        'WHERE scientific_name = ANY(:n)'), {'n': list(names)})}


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
    return {r[0]: (r[1], float(r[2]), (r[3], r[4])) for r in conn.execute(text(
        'SELECT scientific_name, species_id, audio_min_confidence, audio_season_from, audio_season_to FROM species '
        'WHERE scientific_name = ANY(:n)'), {'n': list(names)})}


def store_result(conn, upload, results, below_percent):
    """Write one file's recording and detections. ``results``: [(classifier_id, rows)], birds
    first. Returns (stored, below_stored, recording_id)."""
    recording_id, _new = cv.upsert_recording(
        conn, filename=upload['original_name'], location_id=upload['location_id'],
        started=upload['recorded_at'], duration_min=round((upload['duration_s'] or 300) / 60, 3),
        classifier_id=results[0][0])
    day = _local_day(upload['recorded_at'])
    stored = below_stored = 0
    for classifier_id, rows in results:
        species = _resolve_species(conn, rows)
        kept, below = {}, {}
        for _f, start, end, sci, _common, conf in rows:
            sp_id, thr, season = species[sci]
            if not in_season(day, season):
                continue
            key = (recording_id, sp_id, start, end)
            if conf >= thr:
                kept[key] = conf
            elif below_percent > 0:
                # a fixed draw per detection: re-running a file picks the same ones
                if random.Random(f'{recording_id}:{sp_id}:{start}').random() * 100 < below_percent:
                    below[key] = conf
        cv.upsert_detections(conn, kept, classifier_id)
        data = [{'r': k[0], 's': k[1], 'a': k[2], 'b': k[3], 'c': v, 'm': classifier_id}
                for k, v in below.items()]
        if data:
            conn.execute(text("""
                INSERT INTO audio_below_threshold_detections
                    (recording_id, species_id, start_s, end_s, confidence, classifier_id)
                VALUES (:r, :s, :a, :b, :c, :m)
                ON CONFLICT (recording_id, species_id, start_s, end_s) DO NOTHING"""), data)
        stored += len(kept)
        below_stored += len(below)
    return stored, below_stored, recording_id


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


def _classifier_ids(app, conn):
    """(BirdNET's, FrogNET's or None) for what the server runs now."""
    analyzer = analyzer_version(app)
    model = frog_model(app)
    # The model's folder names its version, e.g. .../FrogNET_3/frog_net.tflite
    frogs = (cv.get_or_create(conn, *cv.parse_model(os.path.basename(os.path.dirname(model))), analyzer)
             if model else None)
    return cv.get_or_create(conn, 'BirdNET', BIRDNET_MODEL, analyzer), frogs


def _run_frogs(app, conn, present, in_dir, work, frog_runner, below_percent):
    """FrogNET over the files recorded in the season of at least one of its species."""
    names = frog_species(app)
    season = seasons(conn, names)
    chosen = [u for u in present if any(in_season(_local_day(u['recorded_at']), season.get(n)) for n in names)]
    if not chosen:
        return []
    known = thresholds(conn)
    floor = FLOOR_WITH_SAMPLING if below_percent > 0 else min(known.get(n, DEFAULT_THRESHOLD) for n in names)
    conn.commit()
    frog_in, frog_out = os.path.join(work, 'frog_in'), os.path.join(work, 'frog_out')
    os.makedirs(frog_in)
    os.makedirs(frog_out)
    for u in chosen:
        _link(os.path.join(in_dir, u['stored_name']), os.path.join(frog_in, u['stored_name']))
    return frog_runner(app, frog_in, frog_out, floor)


def _classify(app, conn, uploads, runner, floor, below_percent, log, ids, frog_runner):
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
            frogs = _run_frogs(app, conn, present, in_dir, work, frog_runner, below_percent) if ids[1] else []
            strangers = {d[0] for d in detections + frogs} - {u['stored_name'] for u in present}
            if strangers:      # else its detections would be lost and the file saved as silent
                raise BirdnetFailed(f'BirdNET reported unknown files: {sorted(strangers)[:3]}')
        except (BirdnetFailed, subprocess.TimeoutExpired, OSError) as exc:
            if len(present) > 1:
                log(f'batch of {len(present)} failed ({str(exc)[:120]}); trying files one by one')
                done = failed = 0
                for u in present:
                    d, f = _classify(app, conn, [u], runner, floor, below_percent, log, ids, frog_runner)
                    done, failed = done + d, failed + f
                return done, failed
            _mark_failed(conn, present[0], str(exc))
            conn.commit()
            return 0, 1
        by_file = {}
        for part, found in enumerate((detections, frogs)):
            for row in found:
                by_file.setdefault(row[0], ([], []))[part].append(row)
        done = failed = 0
        for u in present:
            try:
                birds, frog_rows = by_file.get(u['stored_name'], ([], []))
                results = [(ids[0], birds)] + ([(ids[1], frog_rows)] if frog_rows else [])
                stored, below, rec = store_result(conn, u, results, below_percent)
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


def _cut_and_clean(app, conn, summary, log, stuck):
    """Cut what is ready and delete what may go. Needs no BirdNET and little CPU."""
    from . import audio_cut, audio_retention
    try:
        cut = audio_cut.cut_pending(app, conn, log, stuck=stuck)
    except Exception as exc:                              # the queue must go on; the next run tries again
        conn.rollback()
        log(f'cutting failed: {exc}')
        cut = {}
    conn.commit()
    removed = audio_retention.cleanup(app, conn, log)
    for total, part in ((summary['cut'], cut), (summary['retention'], removed)):
        for key, value in part.items():
            total[key] += value
    if cut and (cut['cut'] or cut['failed']):
        log(f"segments: {cut['cut']} cut, {cut['failed']} failed ({cut['files']} file(s) closed)")


def run_once(app, conn, max_files=None, runner=run_birdnet, log=print, use_locks=True,
             frog_runner=run_frognet):
    """Process the queue until it is empty (or ``max_files``). Returns a summary dict.

    Classified files are cut and may leave the server while the queue is still long
    (``audio_cut``)."""
    summary = {'done': 0, 'failed': 0, 'skipped_reason': None, 'cut': {'cut': 0, 'failed': 0, 'files': 0},
               'retention': {'deleted': 0, 'freed': 0, 'parts': 0}}
    stuck = set()
    handled, ids = set(), None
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
                if ids is None and queued(conn):       # a broken BirdNET must not use up the attempts
                    ids = _classifier_ids(app, conn)
                    conn.commit()
                batch = claim_batch(conn, limit, handled) if ids else []
                conn.commit()
                if not batch:
                    break
                handled.update(u['id'] for u in batch)
                floor = FLOOR_WITH_SAMPLING if below_percent > 0 else min(
                    [DEFAULT_THRESHOLD] + list(thresholds(conn).values()))
                conn.commit()      # BirdNET may run for minutes; an idle transaction is killed after 5
                t0 = time.monotonic()
                done, failed = _classify(app, conn, batch, runner, floor, below_percent, log, ids, frog_runner)
                summary['done'] += done
                summary['failed'] += failed
                log(f'batch of {len(batch)}: {done} done, {failed} failed, {time.monotonic() - t0:.0f} s')
            finally:
                if use_locks:
                    deepfaune.release()
            _cut_and_clean(app, conn, summary, log, stuck)
        # Every run, even when DeepFaune held the classification back.
        _cut_and_clean(app, conn, summary, log, stuck)
    finally:
        if use_locks:
            own.release()
    return summary
