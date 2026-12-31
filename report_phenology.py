# SPDX-License-Identifier: AGPL-3.0-only
"""Dates of arrival and of vocal activity for the PAM report.

``fetch`` counts detections per species and day in pam_db, the rest is pure.

* A day **counts** with at least ``MIN_DAILY`` detections over all recorders.
  Activity is **sustained** where ``NEED_DAYS`` counting days fall within
  ``WINDOW_DAYS``. A bird that has arrived keeps singing; a burst of
  misclassifications is usually over the next day.
* The start is the first sustained day of the period, the end the last one.
  ``LOOK`` days on each side are read too, so a species already singing before
  the period is not given an "arrival" on its first day.
* A date is only a **bound** (``bound``) when listening grew just before it: with
  half as many recorders or fewer in the month before, the species may have been
  there unheard. The same holds for the end.
* A start is **doubtful** when it lies more than ``GAP_DAYS`` before the day by
  which a tenth of the period's detections had come, or when most checked
  detections of the species were wrong; not when verifiers confirmed a detection
  within ``CONFIRM_DAYS`` of it.
* **Arrival** is stated for regular summer visitors only, and not for one that is
  heard here in December or January. The last sustained day is the end of song,
  not departure.
"""
import statistics
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import text

from . import gap_analysis as ga
from .report_compare import _LOCAL_DAY, _WINDOWS, _window_params

MIN_DAILY, WINDOW_DAYS, NEED_DAYS = 3, 7, 3
LOOK = 40
BEFORE_DAYS = 30
GAP_DAYS = 30
CONFIRM_DAYS = 14
WINTER_MAX = 9
ARRIVAL_CUTOFF = (5, 31)       # later starts are a first hearing, not an arrival
PEAK_MIN_EFFORT = 0.25         # of the best week's recorder-days

# Regular summer visitors in Ukraine whose first song dates the arrival. Species
# that partly winter are left out; both names where the taxonomy has changed.
SUMMER_VISITORS = frozenset("""
Cuculus canorus|Upupa epops|Jynx torquilla|Oriolus oriolus|Streptopelia turtur|Caprimulgus europaeus
Apus apus|Merops apiaster|Hirundo rustica|Delichon urbicum|Riparia riparia|Anthus trivialis
Anthus campestris|Motacilla flava|Luscinia luscinia|Luscinia megarhynchos|Luscinia svecica
Phoenicurus phoenicurus|Phylloscopus collybita|Phylloscopus sibilatrix|Phylloscopus trochilus
Sylvia atricapilla|Sylvia borin|Curruca communis|Sylvia communis|Curruca curruca|Sylvia curruca
Curruca nisoria|Sylvia nisoria|Hippolais icterina|Acrocephalus arundinaceus|Acrocephalus scirpaceus
Acrocephalus palustris|Acrocephalus schoenobaenus|Locustella fluviatilis|Locustella luscinioides
Locustella naevia|Ficedula albicollis|Ficedula parva|Ficedula hypoleuca|Muscicapa striata
Lanius collurio|Ciconia ciconia|Ciconia nigra|Crex crex|Porzana porzana|Coturnix coturnix
Pernis apivorus|Turdus philomelos|Columba palumbus|Columba oenas|Scolopax rusticola
Saxicola rubetra|Ixobrychus minutus|Botaurus minutus|Otus scops|Chlidonias hybrida
""".strip().replace('\n', '|').split('|'))


def fetch(conn, windows, inst_condition, inst_params, threshold,
          species_condition='TRUE', species_params=None,
          score_filter_sql='d.confidence >= :confidence'):
    """({window: {species: {day: (detections, confirmed)}}}, {window: {day: recorders}})."""
    wide = [{'start': w['start'] - timedelta(LOOK), 'end': w['end'] + timedelta(LOOK)} for w in windows]
    params = dict(inst_params, **(species_params or {}), **_window_params(wide),
                  confidence=threshold - 0.5 * 10 ** -ga.SCORE_DECIMALS,
                  classes=list(ga.TAXON_GROUPS['all']))
    recorders = defaultdict(dict)
    for idx, day, n in conn.execute(text(f"""
        SELECT w.idx, {_LOCAL_DAY}, COUNT(DISTINCT r.location_id)
        FROM recordings r JOIN locations l ON l.location_id = r.location_id
        JOIN {_WINDOWS} ON {_LOCAL_DAY} BETWEEN w.d0 AND w.d1
        WHERE {inst_condition}
        GROUP BY 1, 2
    """), params).fetchall():
        recorders[idx][day] = int(n)
    daily = defaultdict(lambda: defaultdict(dict))
    for idx, sid, day, n, k in conn.execute(text(f"""
        SELECT w.idx, d.species_id, {_LOCAL_DAY}, COUNT(DISTINCT d.detection_id),
               COUNT(DISTINCT d.detection_id) FILTER (WHERE dvm.verification_result = 1)
        FROM detections d
        JOIN recordings r ON r.recording_id = d.recording_id
        JOIN locations l ON l.location_id = r.location_id
        JOIN species s ON s.species_id = d.species_id
        JOIN {_WINDOWS} ON {_LOCAL_DAY} BETWEEN w.d0 AND w.d1
        LEFT JOIN detection_verification_map dvm ON dvm.detection_id = d.detection_id
        WHERE ((({score_filter_sql}) AND dvm.verification_result IS DISTINCT FROM 0)
               OR dvm.verification_result = 1)
          AND {inst_condition}
          AND s.class = ANY(:classes)
          AND ({species_condition})
        GROUP BY 1, 2, 3
    """), params).fetchall():
        daily[idx][sid][day] = (int(n), int(k))
    return daily, recorders


def sustained(days):
    """Sorted days of sustained activity from {day: (detections, confirmed)}."""
    counting = sorted(d for d, (n, _k) in days.items() if n >= MIN_DAILY)
    out = set()
    for i in range(len(counting) - NEED_DAYS + 1):
        if (counting[i + NEED_DAYS - 1] - counting[i]).days < WINDOW_DAYS:
            out.update(counting[i:i + NEED_DAYS])
    return sorted(out)


def _is_bound(day, recorders, step):
    """Whether listening beyond ``day`` (step -1 before, +1 after) was too thin to
    say that the species was silent there."""
    around = [recorders.get(day + timedelta(step * i), 0) for i in range(1, BEFORE_DAYS + 1)]
    return 2 * statistics.median(around) <= recorders.get(day, 0)


def _peak(days, recorders, start, end):
    """(first, last day) of the week with most detections per recorder-day."""
    weeks = []
    d = start
    while d + timedelta(6) <= end:
        week = [d + timedelta(i) for i in range(7)]
        weeks.append((d, sum(days.get(x, (0, 0))[0] for x in week), sum(recorders.get(x, 0) for x in week)))
        d += timedelta(1)
    need = PEAK_MIN_EFFORT * max((e for _d, _n, e in weeks), default=0)
    rated = [(n / e, d) for d, n, e in weeks if e and e >= need and n]
    if not rated:
        return None
    best = max(rated, key=lambda r: (r[0], -r[1].toordinal()))[1]
    return best, best + timedelta(6)


def events(days, recorders, start, end, unreliable=False):
    """Dates of one species in one period, or None without sustained activity.

    ``start`` / ``end`` are dates; ``before`` / ``after`` say that activity runs over
    the edge of the period, ``start_bound`` / ``end_bound`` that the date is only
    "not later than" / "not earlier than".
    """
    runs = sustained(days)
    inside = [d for d in runs if start <= d <= end]
    if not inside:
        return None
    first, last = inside[0], inside[-1]
    total = sum(n for d, (n, _k) in days.items() if start <= d <= end)
    seen, tenth = 0, first
    for d in sorted(d for d in days if start <= d <= end):
        seen += days[d][0]
        if seen >= 0.1 * total:
            tenth = d
            break
    confirmed = any(k for d, (_n, k) in days.items() if 0 <= (d - first).days <= CONFIRM_DAYS)
    return {
        'start': first, 'end': last,
        'before': any(start - timedelta(BEFORE_DAYS) <= d < start for d in runs),
        'after': any(end < d <= end + timedelta(BEFORE_DAYS) for d in runs),
        'start_bound': _is_bound(first, recorders, -1), 'end_bound': _is_bound(last, recorders, 1),
        'confirmed': confirmed,
        'doubtful': not confirmed and (unreliable or (tenth - first).days > GAP_DAYS),
        'tenth': tenth,
        'peak': _peak(days, recorders, start, end),
        'n_days': sum(1 for d in days if start <= d <= end),
    }


def build(windows, daily, recorders, species, unreliable=()):
    """Dates of every species in every window.

    ``species``: report rows with ``id`` and ``latin``. Returns ``{'years': labels,
    'arrivals': {id: {window: events or None}}, 'activity': {id: events}}``; a
    window missing from ``arrivals[id]`` had no recordings.
    """
    last = len(windows) - 1
    arrivals, activity = {}, {}
    for row in species:
        sid = row['id']
        found = {}
        for i, w in enumerate(windows):
            if not any(w['start'] <= d <= w['end'] for d in recorders.get(i, ())):
                continue
            found[i] = events(daily.get(i, {}).get(sid, {}), recorders[i], w['start'], w['end'],
                              sid in unreliable)
        winter = {}
        for i in range(len(windows)):
            winter.update({d: n for d, (n, _k) in daily.get(i, {}).get(sid, {}).items() if d.month in (12, 1)})
        if found.get(last):
            activity[sid] = found[last]
        if row['latin'] in SUMMER_VISITORS and sum(winter.values()) <= WINTER_MAX:
            dated = {i: arrival(e) for i, e in found.items()}
            if any(dated.values()):
                arrivals[sid] = dated
    return {'years': [w['label'] for w in windows], 'arrivals': arrivals, 'activity': activity}


def arrival(event):
    """The event if its start can stand for an arrival, else None."""
    if not event or event['before']:
        return None
    start = event['start']
    return event if start <= date(start.year, *ARRIVAL_CUTOFF) and start.month >= 2 else None
