# SPDX-License-Identifier: AGPL-3.0-only
"""Comparison of the PAM report period with the same period of earlier years.

``fetch`` aggregates in pam_db (detections run to millions of rows) and
``build`` turns the rows into the tables of the report; ``build`` is pure.

Rules (decided with the user 2026-12-31):

* the numbers of every year are automatic detections at the report's threshold
  plus confirmed ones, minus rejected ones, also in a verified-only report:
  how much was verified differs between years far more than nature does. In a
  verified-only report the *list* of species stays verified;
* the minimum number of detections has to be reached in one of the years, not
  in each. A year below it keeps its numbers and is marked;
* Red Data Book species need a confirmed detection in one of the years;
* a year without recordings is a gap, never zero; so is a year whose recordings
  were not run through the classifier that finds the species (FrogNET for
  amphibians): nobody looked, so nothing can be said.
"""
from collections import Counter, defaultdict

from sqlalchemy import text

from . import gap_analysis as ga
from . import report_metrics as rm

MAX_TABLE_YEARS = 5
MAX_YEARS_BACK = 15

_LOCAL_DAY = "(r.datetime_start AT TIME ZONE :tz)::date"
_WINDOWS = ("(SELECT * FROM unnest(CAST(:w_idx AS int[]), CAST(:w_start AS date[]), "
            "CAST(:w_end AS date[])) AS u(idx, d0, d1)) w")


def _window_params(windows):
    return {'tz': ga.LOCAL_TZ, 'w_idx': list(range(len(windows))),
            'w_start': [w['start'] for w in windows], 'w_end': [w['end'] for w in windows]}


def windows_for(conn, inst_condition, inst_params, start, end, today=None, from_year=None):
    """(windows, reason). ``reason`` says why there is nothing to compare with:
    'too_long' (period over a year), 'no_data' (no recordings in earlier years).

    Windows go back to the first year with recordings (or ``from_year``); years
    without recordings in between stay in the list with ``recorder_days`` 0.
    """
    first = conn.execute(text(f"""
        SELECT EXTRACT(YEAR FROM MIN({_LOCAL_DAY}))::int
        FROM recordings r JOIN locations l ON l.location_id = r.location_id
        WHERE {inst_condition} AND {_LOCAL_DAY} >= DATE '2010-01-01'
    """), dict(inst_params, tz=ga.LOCAL_TZ)).scalar()
    if first is None:
        return [], 'no_data'
    # A season crossing New Year starts in the year before its recordings.
    first = max(first - (1 if start.year != end.year else 0), start.year - MAX_YEARS_BACK)
    if from_year:
        first = max(first, from_year)
    windows = rm.year_windows(start, end, min(first, start.year), today)
    if windows is None:
        return [], 'too_long'
    rows = conn.execute(text(f"""
        SELECT w.idx, COUNT(DISTINCT (r.location_id, {_LOCAL_DAY}))
        FROM recordings r JOIN locations l ON l.location_id = r.location_id
        JOIN {_WINDOWS} ON {_LOCAL_DAY} BETWEEN w.d0 AND w.d1
        WHERE {inst_condition}
        GROUP BY 1
    """), dict(inst_params, **_window_params(windows))).fetchall()
    days = {int(i): int(n) for i, n in rows}
    for i, w in enumerate(windows):
        w['recorder_days'] = days.get(i, 0)
    while len(windows) > 1 and not windows[0]['recorder_days']:
        windows.pop(0)
    if len(windows) < 2:
        return [], 'no_data'
    return windows, None


def fetch(conn, windows, inst_condition, inst_params, threshold,
          species_condition='TRUE', species_params=None,
          score_filter_sql='d.confidence >= :confidence'):
    """Rows for ``build``: effort, detections per species and place, classifier releases."""
    params = dict(inst_params, **(species_params or {}), **_window_params(windows),
                  confidence=threshold - 0.5 * 10 ** -ga.SCORE_DECIMALS,
                  classes=list(ga.TAXON_GROUPS['all']))
    effort = conn.execute(text(f"""
        SELECT w.idx, r.location_id, COUNT(DISTINCT {_LOCAL_DAY}) AS days,
               COALESCE(SUM(r.duration_minutes), 0) / 60.0 AS hours
        FROM recordings r JOIN locations l ON l.location_id = r.location_id
        JOIN {_WINDOWS} ON {_LOCAL_DAY} BETWEEN w.d0 AND w.d1
        WHERE {inst_condition}
        GROUP BY 1, 2
    """), params).fetchall()
    # classifier_id is part of the grouping, so days are gathered as arrays and
    # merged in Python: two releases may both have detections on one day.
    rows = conn.execute(text(f"""
        SELECT w.idx, r.location_id, d.species_id, c.name || ' ' || c.model_version AS release,
               ARRAY_AGG(DISTINCT {_LOCAL_DAY}) AS days,
               ARRAY_AGG(DISTINCT {_LOCAL_DAY}) FILTER (WHERE dvm.verification_result = 1) AS confirmed_days,
               COUNT(DISTINCT d.detection_id) AS n,
               COUNT(DISTINCT d.detection_id) FILTER (WHERE dvm.verification_result = 1) AS n_confirmed
        FROM detections d
        JOIN recordings r ON r.recording_id = d.recording_id
        JOIN locations l ON l.location_id = r.location_id
        JOIN species s ON s.species_id = d.species_id
        JOIN {_WINDOWS} ON {_LOCAL_DAY} BETWEEN w.d0 AND w.d1
        LEFT JOIN classifiers c ON c.classifier_id = d.classifier_id
        LEFT JOIN detection_verification_map dvm ON dvm.detection_id = d.detection_id
        WHERE ((({score_filter_sql}) AND dvm.verification_result IS DISTINCT FROM 0)
               OR dvm.verification_result = 1)
          AND {inst_condition}
          AND s.class = ANY(:classes)
          AND ({species_condition})
        GROUP BY 1, 2, 3, 4
    """), params).fetchall()
    ids = sorted({r[2] for r in rows})
    species = {}
    if ids:
        for r in conn.execute(text("""
            SELECT species_id, common_name_uk, common_name_en, scientific_name,
                   "class", order_rank, family, redbook2021
            FROM species WHERE species_id = ANY(:ids)
        """), {'ids': ids}).fetchall():
            species[r[0]] = {'name_uk': r[1] or r[3], 'name_en': r[2] or r[3], 'latin': r[3],
                             'class': r[4], 'order': r[5], 'family': r[6], 'redbook': r[7]}
    return {'effort': [tuple(r) for r in effort], 'detections': [tuple(r) for r in rows],
            'species': species}


def _points(ids, locations):
    """Points of the measured locations only (coord_quality.py)."""
    return [(locations[i]['lat'], locations[i]['lon']) for i in sorted(ids)
            if i in locations and locations[i].get('precise', True)]


def build(windows, raw, locations, min_detections=1, verified_only=False):
    """Tables of the comparison; the last window is the report period."""
    last = len(windows) - 1
    effort = defaultdict(dict)
    hours = Counter()
    for idx, lid, days, h in raw['effort']:
        effort[idx][lid] = int(days)
        hours[idx] += float(h or 0)

    days_of = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))       # sid, idx, lid
    confirmed_of = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    counts, confirmed_counts = defaultdict(Counter), defaultdict(Counter)
    releases = defaultdict(lambda: defaultdict(Counter))                       # sid, idx
    used = defaultdict(set)              # idx -> classifiers (without version) with any detection
    for idx, lid, sid, release, days, confirmed_days, n, n_confirmed in raw['detections']:
        days_of[sid][idx][lid].update(days or ())
        confirmed_of[sid][idx][lid].update(confirmed_days or ())
        counts[sid][idx] += n
        confirmed_counts[sid][idx] += n_confirmed
        if release:
            releases[sid][idx][release] += n
            used[idx].add(release.rsplit(' ', 1)[0])

    best = max((sum(effort[i].values()) for i in range(len(windows))), default=0)
    boots, years = {}, []
    for i, w in enumerate(windows):
        eff = effort[i]
        total = sum(eff.values())
        eligible = sum(1 for n in eff.values() if n >= rm.MIN_EFFORT_DAYS)
        boots[i] = rm.Bootstrap(eff)
        years.append(dict(w, recorder_days=total, hours=hours[i], n_recorders=len(eff),
                          n_eligible=eligible, has_effort=total > 0,
                          low=bool(total) and (eligible < rm.MIN_RECORDERS
                                               or total < rm.LOW_EFFORT_FRACTION * best),
                          common=len(set(eff) & set(effort[last])),
                          distances=rm.distances(_points(eff, locations))))
    # The year the report period is measured against: the latest one with enough effort.
    base = next((i for i in range(last - 1, -1, -1)
                 if years[i]['has_effort'] and not years[i]['low']), None)

    species, new, missing, mixed = [], [], [], {}
    not_analysed = defaultdict(set)      # idx -> classifiers never run on that year
    for sid, info in raw['species'].items():
        reached = confirmed_counts[sid] if verified_only else counts[sid]
        if max(reached.values(), default=0) < min_detections:
            continue
        if info['redbook'] and not sum(confirmed_counts[sid].values()):
            continue
        finders = {r.rsplit(' ', 1)[0] for c in releases[sid].values() for r in c}
        cells = {}
        for i, y in enumerate(years):
            if not y['has_effort']:
                continue
            if finders and not finders & used[i]:
                not_analysed[i] |= finders
                continue
            per = days_of[sid][i]
            present = {lid for lid, d in per.items()
                       if rm.is_present(len(d), len(confirmed_of[sid][i][lid]))}
            rate, lo, hi = boots[i].rate({lid: len(d) for lid, d in per.items()})
            cells[i] = {'n': counts[sid][i], 'n_locations': len(present),
                        'share': rm.share(present, effort[i])[0], 'rate': rate, 'low': lo, 'high': hi,
                        'below_min': 0 < counts[sid][i] < min_detections,
                        'distances': rm.distances(_points(present, locations))}
        verdict = None
        if base in cells and last in cells and not years[last]['low']:
            a, b = cells[last], cells[base]
            if a['n'] or b['n']:
                verdict = rm.change((a['rate'], a['low'], a['high']), (b['rate'], b['low'], b['high']))
        row = dict(info, id=sid, category=info['class'] or 'other', cells=cells, change=verdict)
        species.append(row)
        before = sum(counts[sid][i] for i in range(last))
        if counts[sid][last] and not before and len(cells) > 1:
            new.append(row)
        elif before and not counts[sid][last] and last in cells:
            missing.append(row)
        main = {i: c.most_common(1)[0][0] for i, c in releases[sid].items() if c}
        if len(set(main.values())) > 1:
            mixed[sid] = main
    release_years = defaultdict(set)
    for main in mixed.values():
        for i, release in main.items():
            release_years[release].add(i)
    return {'years': years, 'base': base, 'species': species, 'new': new, 'missing': missing,
            'n_mixed': len(mixed),
            'not_analysed': {years[i]['label']: sorted(v) for i, v in sorted(not_analysed.items())},
            'mixed': {k: [years[i]['label'] for i in sorted(v)] for k, v in sorted(release_years.items())}}
