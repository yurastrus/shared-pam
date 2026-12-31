# SPDX-License-Identifier: AGPL-3.0-only
"""
PAM detection import utilities.

Designed to be extensible: add new classifiers/formats by subclassing
BaseDetectionImporter and registering in IMPORTERS.

Two species-resolution modes are supported (``species_lookup_mode``):
  * ``'scientific'`` — the file carries a scientific name; species are upserted
    by ``scientific_name`` (BirdNET Analyzer CSV).
  * ``'common'``     — the file carries only an English common name (Raven
    Selection Tables from BirdNET Analyzer / Chirpity). Species are resolved
    against existing ``species.common_name_en``; unmatched rows are skipped and
    reported (new species are never created, since there is no scientific name).

Model accounting: every import is tagged with a ``model_id`` (from the
``models`` table). Detections stay one row per biological event
``(recording_id, species_id, start_s, end_s)``, and each model's score goes
into its own ``detections`` column, named by ``models.conf_column``
(migration 0006). An import writes ONLY its own column, so models never
overwrite one another; BirdNET's column keeps the historical name
``confidence``, which is the only thing distinguishing it.

A model with no ``conf_column`` cannot be imported — there is nowhere to store
its scores — and ``process_batch`` refuses such an import outright.
"""

from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass
from typing import Optional
import re
import os
import csv
import io
from datetime import datetime

from sqlalchemy import text

from . import classifier_versions as cv


@dataclass
class DetectionRow:
    recording_filename: str
    start_s: float
    end_s: float
    scientific_name: Optional[str] = None
    common_name_en: Optional[str] = None
    confidence: Optional[float] = None
    model: Optional[str] = None                 # these two are written by the owner's GPU program
    analyzer_version: Optional[str] = None


def _parse_datetime_from_filename(filename: str) -> Optional[datetime]:
    """Extract recording datetime from an audio filename: PREFIX_YYYYMMDD_HHMMSS.ext."""
    m = re.search(r'_(\d{8})_(\d{6})\.', filename, re.IGNORECASE)
    if m:
        try:
            return datetime.strptime(m.group(1) + m.group(2), '%Y%m%d%H%M%S')
        except ValueError:
            pass
    return None


def _basename_from_path(filepath: str) -> str:
    """Normalise a (possibly Windows) path to its basename."""
    return os.path.basename((filepath or '').replace('\\', '/').strip())


def _parse_confidence(raw: Optional[str]) -> Optional[float]:
    """Parse a confidence/score string; return a float in [0, 1] or None."""
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    try:
        c = float(raw)
    except ValueError:
        return None
    return c if 0.0 <= c <= 1.0 else None


class BaseDetectionImporter(ABC):
    """Base class for classifier/format-specific parsers."""

    name: str   # display name shown in UI
    key: str    # identifier used in API calls
    # How the processor maps rows to species:
    #   'scientific' — by DetectionRow.scientific_name (creates species)
    #   'common'     — by DetectionRow.common_name_en against existing species
    species_lookup_mode: str = 'scientific'

    @abstractmethod
    def parse_csv(self, content: str) -> list:
        """Parse file text and return list of DetectionRow."""
        pass

    @abstractmethod
    def parse_datetime(self, filename: str) -> Optional[datetime]:
        """Extract recording datetime from audio filename."""
        pass

    def is_empty_content(self, content: str) -> bool:
        lines = [l for l in content.splitlines() if l.strip()]
        return len(lines) <= 1


class BirdNETImporter(BaseDetectionImporter):
    """
    Parses BirdNET Analyzer output CSV files.
    Handles both current format (spaces in headers) and older R-exported format (dots).
    """

    name = 'BirdNET CSV'
    key = 'birdnet'
    species_lookup_mode = 'scientific'

    _COLUMNS = {
        'start_s':         ['Start (s)',       'Start..s.',       'start_s'],
        'end_s':           ['End (s)',          'End..s.',         'end_s'],
        'scientific_name': ['Scientific name',  'Scientific.name', 'scientific_name'],
        'common_name_en':  ['Common name',      'Common.name',     'common_name_en'],
        'confidence':      ['Confidence',       'confidence'],
        'filepath':        ['File',             'filepath',        'filename'],
        'model':            ['model'],
        'analyzer_version': ['analyzer_version'],
    }

    def _resolve_columns(self, headers: list) -> dict:
        return {
            field: next((c for c in candidates if c in headers), None)
            for field, candidates in self._COLUMNS.items()
        }

    def parse_csv(self, content: str) -> list:
        reader = csv.DictReader(io.StringIO(content))
        headers = list(reader.fieldnames or [])
        cols = self._resolve_columns(headers)

        for required in ('start_s', 'end_s', 'scientific_name', 'filepath'):
            if cols[required] is None:
                raise ValueError(
                    f"Cannot find required column '{required}' in headers: {headers}"
                )

        # BirdNET writes the absolute audio path UNQUOTED into the trailing
        # 'File' column. When that path contains commas (e.g. a localised folder
        # like "…, головний канал @ …"), csv splits it across the row's overflow
        # fields — File keeps only the part up to the first comma and the rest
        # lands under DictReader's restkey (None). Rejoin them with commas so the
        # basename is recovered intact. Only safe when 'File' is the last column,
        # which it always is in BirdNET output.
        filepath_is_last = bool(headers) and headers[-1] == cols['filepath']

        rows = []
        for r in reader:
            try:
                raw_path = r.get(cols['filepath'])
                overflow = r.get(None)  # restkey: fields past the last header
                if filepath_is_last and overflow:
                    raw_path = ','.join([raw_path or '', *overflow])
                filename = _basename_from_path(raw_path)
                if not filename:
                    continue

                sci = (r.get(cols['scientific_name']) or '').strip()
                if not sci:
                    continue

                start_s = float(r[cols['start_s']])
                end_s   = float(r[cols['end_s']])

                confidence = _parse_confidence(r.get(cols['confidence'])) if cols['confidence'] else None

                common = None
                if cols['common_name_en']:
                    raw = (r.get(cols['common_name_en']) or '').strip()
                    if raw:
                        common = raw

                rows.append(DetectionRow(
                    scientific_name=sci,
                    common_name_en=common,
                    start_s=start_s,
                    end_s=end_s,
                    confidence=confidence,
                    recording_filename=filename,
                    **{f: (r.get(cols[f]) or '').strip() or None
                       for f in ('model', 'analyzer_version') if cols[f]},
                ))
            except (ValueError, TypeError, KeyError):
                continue

        return rows

    def parse_datetime(self, filename: str) -> Optional[datetime]:
        return _parse_datetime_from_filename(filename)


class RavenSelectionTableImporter(BaseDetectionImporter):
    """
    Parses Raven Selection Table exports (tab-separated .txt).

    Both BirdNET Analyzer and Chirpity export this format, so one parser covers
    both. The only structural difference is that BirdNET adds a 'Species Code'
    column; Chirpity does not. Neither carries a scientific name, so species are
    resolved by common name (``species_lookup_mode = 'common'``).

    Notes:
      * A single Raven table may span many recordings — the recording is taken
        per-row from the 'Begin Path' column (basename of the .wav).
      * BirdNET emits "nocall" rows (no detection); these are skipped.
      * Confidence ('Confidence' or 'Score') is already in [0, 1] for both tools.
    """

    name = 'Raven Selection Table'
    key = 'raven'
    species_lookup_mode = 'common'

    _COLUMNS = {
        'begin_time':     ['Begin Time (s)'],
        'end_time':       ['End Time (s)'],
        'file_offset':    ['File Offset (s)'],
        'common_name_en': ['Common Name', 'Common name'],
        'confidence':     ['Confidence', 'Score'],
        'filepath':       ['Begin Path', 'Begin File'],
    }

    _SKIP_LABELS = {'nocall', 'no call', 'noise'}

    def _resolve_columns(self, headers: list) -> dict:
        return {
            field: next((c for c in candidates if c in headers), None)
            for field, candidates in self._COLUMNS.items()
        }

    def parse_csv(self, content: str) -> list:
        reader = csv.DictReader(io.StringIO(content), delimiter='\t')
        headers = list(reader.fieldnames or [])
        cols = self._resolve_columns(headers)

        for required in ('begin_time', 'end_time', 'common_name_en', 'filepath'):
            if cols[required] is None:
                raise ValueError(
                    f"Cannot find required column '{required}' in Raven headers: {headers}"
                )

        rows = []
        for r in reader:
            try:
                filename = _basename_from_path(r.get(cols['filepath']))
                if not filename:
                    continue

                common = (r.get(cols['common_name_en']) or '').strip()
                if not common or common.lower() in self._SKIP_LABELS:
                    continue

                # 'Begin/End Time (s)' are positions in Raven's concatenated
                # analysis stream — for a multi-file table they run across the
                # whole batch. The within-recording offset is 'File Offset (s)',
                # which matches the convention used by existing BirdNET
                # detections (0, 3, 6, …). Use the file offset for start_s and
                # carry the selection's duration over to end_s. Rounding kills
                # float noise (e.g. 10006.916000000001) so the values stay
                # float4-stable and the detection upsert keys match cleanly.
                begin = float(r[cols['begin_time']])
                end   = float(r[cols['end_time']])
                duration = round(end - begin, 3)
                if cols['file_offset'] and (r.get(cols['file_offset']) or '').strip():
                    start_s = round(float(r[cols['file_offset']]), 3)
                else:
                    start_s = round(begin, 3)
                end_s = round(start_s + duration, 3)

                confidence = _parse_confidence(r.get(cols['confidence'])) if cols['confidence'] else None

                rows.append(DetectionRow(
                    scientific_name=None,
                    common_name_en=common,
                    start_s=start_s,
                    end_s=end_s,
                    confidence=confidence,
                    recording_filename=filename,
                ))
            except (ValueError, TypeError, KeyError):
                continue

        return rows

    def parse_datetime(self, filename: str) -> Optional[datetime]:
        return _parse_datetime_from_filename(filename)


IMPORTERS = {
    'birdnet': BirdNETImporter(),
    'raven':   RavenSelectionTableImporter(),
}

_DETECTION_BATCH_SIZE = 300

# Which confidence threshold an import applies (PAMImportProcessor.threshold_mode).
THRESHOLD_SINGLE = 'single'      # confidence_threshold, the same for every species
THRESHOLD_SPECIES = 'species'    # species.audio_min_confidence of each detection's species
THRESHOLD_MODES = (THRESHOLD_SPECIES, THRESHOLD_SINGLE)


def has_species_thresholds(conf_column: Optional[str]) -> bool:
    """The species thresholds are set for BirdNET-type scores (BirdNET, FrogNET), all kept in
    ``confidence``. Scores of another model (Perch) are on another scale."""
    return conf_column == 'confidence'


# conf_column is interpolated into SQL text, so it is validated before use. It
# comes from models.conf_column (itself constrained by ck_models_conf_column),
# never from request data — see migration 0006.
_CONF_COLUMN_RE = re.compile(r'^[a-z][a-z0-9_]*$')


class PAMImportProcessor:
    """
    Processes uploaded detection files and inserts them into the PAM database,
    tagging every detection with the importing model.

    Usage:
        processor = PAMImportProcessor(
            get_pam_engine(), location_id, IMPORTERS['raven'],
            model_id=2, conf_column='conf_perch_v2')
        stats = processor.process_batch(request.files.getlist('files'))

    ``threshold_mode`` says which rows are kept:
        'single' (default) — confidence >= ``confidence_threshold``;
        'species'          — confidence >= the species' ``audio_min_confidence``, read
                             from the database for every batch; ``confidence_threshold``
                             is ignored. Only for models that write ``confidence``.
    The season of a species (``audio_season_from/to``) is never applied here.
    """

    def __init__(self, engine, location_id: int, importer: BaseDetectionImporter,
                 duration_minutes=5, model_id: Optional[int] = None,
                 conf_column: Optional[str] = None,
                 confidence_threshold: float = 0.0,
                 classifier: tuple = cv.LEGACY,
                 threshold_mode: str = THRESHOLD_SINGLE):
        if threshold_mode not in THRESHOLD_MODES:
            raise ValueError(f"Unknown threshold_mode: {threshold_mode!r}")
        self.engine = engine
        # (name, model version, analyzer version) for files that do not name them.
        self.classifier = classifier
        self._classifier_ids = {}
        self.location_id = location_id
        self.importer = importer
        # Duration of a single audio file (min) — uniform for the entire import
        # batch, set in the pam/import form (default 5). Stored in
        # recordings.duration_minutes.
        self.duration_minutes = duration_minutes
        # Which model produced these detections, and which detections column
        # holds its score (models.conf_column — see migration 0006). All models
        # are handled identically; there is no special case for the reference.
        self.model_id = model_id
        self.conf_column = conf_column
        # Minimum confidence to import; rows below it are dropped before
        # insertion (set in the pam/import form, default 0.1 at the route layer).
        # Filtering uses each row's own confidence, regardless of model. Rows
        # with NULL confidence are always kept (no value to compare).
        self.confidence_threshold = confidence_threshold
        self.threshold_mode = threshold_mode
        self._species_thresholds = {}     # species_id -> threshold, 'species' mode only
        self.stats = {
            'files_processed': 0,
            'files_empty': 0,
            'files_failed': 0,
            'recordings_new': 0,
            'recordings_existing': 0,
            'detections_inserted': 0,      # new biological events (rows in detections)
            'detections_duplicate': 0,     # events that already existed
            'detections_kept_newer': 0,    # of those: a newer release's score was kept
            'detections_filtered': 0,      # rows dropped below the threshold in force
            'species_count': 0,
            'rows_skipped_unknown_species': 0,  # rows whose common name matched no species
        }
        # common-name -> count, for reporting which labels were dropped
        self._skipped_species = Counter()

    def _species_key(self, row: DetectionRow):
        if self.importer.species_lookup_mode == 'common':
            return (row.common_name_en or '').strip().lower()
        return row.scientific_name

    def process_batch(self, files) -> dict:
        """Process a list of FileStorage objects and return accumulated stats."""
        if self.model_id is None:
            raise ValueError("model_id is required to import detections")
        # A model with no conf_column has nowhere to store its scores. Refuse
        # loudly and early rather than importing detections whose confidence is
        # silently dropped. The route filters such models out of the form, so
        # this is the defence for a hand-crafted request.
        if not self.conf_column:
            raise ValueError(
                "This model cannot store confidences: no conf_column is configured "
                "for it in the models table. Add a detections.conf_<model> column "
                "and set models.conf_column before importing.")
        if not _CONF_COLUMN_RE.match(self.conf_column):
            raise ValueError(f"Invalid conf_column: {self.conf_column!r}")
        if self.threshold_mode == THRESHOLD_SPECIES and not has_species_thresholds(self.conf_column):
            raise ValueError(
                "The thresholds of the species are set for BirdNET scores and do not fit "
                "this model. Import it with one threshold for all species.")

        rows_by_filename = {}

        for f in files:
            try:
                content = f.read().decode('utf-8', errors='replace')
                if self.importer.is_empty_content(content):
                    self.stats['files_empty'] += 1
                    continue
                rows = self.importer.parse_csv(content)
                if not rows:
                    self.stats['files_empty'] += 1
                    continue
                for row in rows:
                    if row.scientific_name:      # BirdNET 3.0 renamed some species
                        row.scientific_name = cv.usual_name(row.scientific_name)
                    rows_by_filename.setdefault(row.recording_filename, []).append(row)
                self.stats['files_processed'] += 1
            except Exception:
                self.stats['files_failed'] += 1

        if not rows_by_filename:
            return self._finalise_stats()

        conn = None
        try:
            conn = self.engine.connect()
            with conn.begin():
                species_ids = self._resolve_species(conn, rows_by_filename)
                if self.threshold_mode == THRESHOLD_SPECIES:
                    self._species_thresholds = self._load_species_thresholds(conn, species_ids)
                for filename, rows in rows_by_filename.items():
                    self._process_recording(conn, filename, rows, species_ids)
        finally:
            if conn:
                conn.close()

        return self._finalise_stats()

    def _finalise_stats(self) -> dict:
        self.stats['skipped_species'] = dict(self._skipped_species)
        return self.stats

    # ── species resolution ──────────────────────────────────────────────────

    def _resolve_species(self, conn, rows_by_filename: dict) -> dict:
        if self.importer.species_lookup_mode == 'common':
            return self._resolve_species_by_common_name(conn, rows_by_filename)
        return self._upsert_species(conn, rows_by_filename)

    def _upsert_species(self, conn, rows_by_filename: dict) -> dict:
        """Scientific-name mode: create/keep species, return {scientific_name: id}."""
        species_map = {}
        for rows in rows_by_filename.values():
            for r in rows:
                if r.scientific_name and r.scientific_name not in species_map:
                    species_map[r.scientific_name] = r.common_name_en

        if not species_map:
            return {}

        conn.execute(text("""
            INSERT INTO species (scientific_name, common_name_en)
            VALUES (:sci, :com)
            ON CONFLICT (scientific_name) DO UPDATE
                SET common_name_en = COALESCE(species.common_name_en, EXCLUDED.common_name_en)
        """), [{'sci': k, 'com': v} for k, v in species_map.items()])

        result = conn.execute(
            text("SELECT scientific_name, species_id FROM species WHERE scientific_name = ANY(:names)"),
            {'names': list(species_map.keys())}
        )
        ids = {row[0]: row[1] for row in result}
        self.stats['species_count'] += len(ids)
        return ids

    def _resolve_species_by_common_name(self, conn, rows_by_filename: dict) -> dict:
        """Common-name mode: resolve against existing species ONLY (never create).

        Returns {lower(common_name_en): species_id}. Common names with no match
        are simply absent from the map; such rows are skipped and reported.
        """
        wanted = set()
        for rows in rows_by_filename.values():
            for r in rows:
                cn = (r.common_name_en or '').strip()
                if cn:
                    wanted.add(cn.lower())

        if not wanted:
            return {}

        result = conn.execute(text("""
            SELECT lower(common_name_en) AS cn, species_id
            FROM species
            WHERE common_name_en IS NOT NULL
              AND lower(common_name_en) = ANY(:names)
        """), {'names': list(wanted)})
        # If two species shared a common name we'd get duplicates; keep the
        # first deterministically (lowest species_id wins via ORDER not needed
        # because such collisions don't exist in this catalogue, but be safe).
        ids = {}
        for row in result:
            ids.setdefault(row.cn, row.species_id)
        self.stats['species_count'] += len(ids)
        return ids

    def _load_species_thresholds(self, conn, species_ids: dict) -> dict:
        """{species_id: audio_min_confidence}. A species new to the table was added just before
        and has the column default (0.9), the same as in the audio worker."""
        if not species_ids:
            return {}
        return {r[0]: float(r[1]) for r in conn.execute(text(
            'SELECT species_id, audio_min_confidence FROM species WHERE species_id = ANY(:ids)'),
            {'ids': list(set(species_ids.values()))})}

    def _threshold(self, species_id: int) -> float:
        if self.threshold_mode == THRESHOLD_SPECIES:
            return self._species_thresholds[species_id]
        return self.confidence_threshold

    # ── recording + detection insertion ──────────────────────────────────────

    def _process_recording(self, conn, filename: str, rows: list, species_ids: dict):
        dt = self.importer.parse_datetime(filename)
        classifier_id = self._classifier_id(conn, rows) if self.conf_column == 'confidence' else None
        row = cv.upsert_recording(conn, filename=filename, location_id=self.location_id, started=dt,
                                  duration_min=self.duration_minutes, classifier_id=classifier_id)

        recording_id, was_inserted = row[0], row[1]
        if was_inserted:
            self.stats['recordings_new'] += 1
        else:
            self.stats['recordings_existing'] += 1

        detections = []
        for r in rows:
            key = self._species_key(r)
            sp = species_ids.get(key)
            if sp is None:
                self.stats['rows_skipped_unknown_species'] += 1
                self._skipped_species[(r.common_name_en or r.scientific_name or '').strip()] += 1
                continue
            # Drop low-confidence detections before insertion. NULL confidence is
            # kept (no value to compare against the threshold).
            if r.confidence is not None and r.confidence < self._threshold(sp):
                self.stats['detections_filtered'] += 1
                continue
            detections.append({'rec': recording_id, 'sp': sp,
                               'start': r.start_s, 'end': r.end_s, 'conf': r.confidence})

        if not detections:
            return

        for i in range(0, len(detections), _DETECTION_BATCH_SIZE):
            batch = detections[i:i + _DETECTION_BATCH_SIZE]
            new_events, dup_events = self._insert_detections_batch(conn, batch, classifier_id)
            self.stats['detections_inserted'] += new_events
            self.stats['detections_duplicate'] += dup_events

    def _classifier_id(self, conn, rows):
        """Release that made this recording's rows: as the file says, else as the importer was told."""
        first = rows[0]
        key = self.classifier
        if first.analyzer_version:
            key = (*(cv.parse_model(first.model) if first.model else self.classifier[:2]),
                   first.analyzer_version)
        if key not in self._classifier_ids:
            self._classifier_ids[key] = cv.get_or_create(conn, *key)
        return self._classifier_ids[key]

    def _insert_detections_batch(self, conn, batch: list, classifier_id=None):
        """
        Single-phase, idempotent upsert for one batch: detections keyed by the
        real unique key (recording_id, species_id, start_s, end_s), with this
        model's score written into its own column (self.conf_column).

        Every model takes the same path — since migration 0006 there is no
        reference/non-reference branch, because the reference model is simply
        the one whose column happens to be named `confidence`.

        Only this model's column is ever written, so importing Perch scores
        cannot disturb BirdNET scores on the same event (and vice versa): a
        model updates its own column and leaves its neighbours untouched.

        Returns (new_events, dup_events).
        """
        col = self.conf_column  # validated in process_batch()

        # Dedup within the batch by natural key — Postgres forbids an
        # ON CONFLICT DO UPDATE from affecting the same row twice in one
        # statement. Keep the max confidence among duplicates.
        deduped = {}
        for d in batch:
            k = (d['rec'], d['sp'], float(d['start']), float(d['end']))
            cur = deduped.get(k)
            if cur is None or (d['conf'] is not None and (cur is None or cur < d['conf'])):
                deduped[k] = d['conf']
        if col == 'confidence':          # the current score: labelled, older scores kept in history
            res = cv.upsert_detections(conn, deduped, classifier_id)
            self.stats['detections_kept_newer'] += res['kept_newer']
            return res['new'], res['updated'] + res['kept_newer']
        keys = list(deduped.keys())

        placeholders, params = [], {}
        for i, (rec, sp, s, e) in enumerate(keys):
            placeholders.append(f"(:rec{i}, :sp{i}, :s{i}, :e{i}, :c{i})")
            params[f'rec{i}'] = rec
            params[f'sp{i}']  = sp
            params[f's{i}']   = s
            params[f'e{i}']   = e
            params[f'c{i}']   = deduped[(rec, sp, s, e)]

        det_sql = text(f"""
            INSERT INTO detections (recording_id, species_id, start_s, end_s, {col})
            VALUES {', '.join(placeholders)}
            ON CONFLICT (recording_id, species_id, start_s, end_s) DO UPDATE
                SET {col} = EXCLUDED.{col}
            RETURNING (xmax = 0) AS was_inserted
        """)
        det_rows = conn.execute(det_sql, params).fetchall()

        new_events = sum(1 for r in det_rows if r.was_inserted)
        return new_events, len(det_rows) - new_events
