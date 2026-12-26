# SPDX-License-Identifier: AGPL-3.0-only
"""Which detections of server-classified audio become verification segments.

Every detection is judged on its own: it is kept when a random number is below the
threshold of its species at that place and month. Nothing waits for the rest of an
upload, and every segment is a fair random draw (``segment_selection.RANDOM``), so all
of them may be used to measure the classifier.

The thresholds follow the verifiers' pace. All coefficients (names below in capitals) are
settings: ``pam_settings.SEGMENT_RATES``, page /<lang>/pam/admin/segment-selection.
A "window" is WINDOW_DAYS (30).

    B    segments the verifiers can take in a window: votes of the last window
         * BUDGET_PER_VOTE, between BUDGET_MIN and BUDGET_MAX
    H    hours of audio uploaded in the last window, at least MIN_HOURS
    N_s  detections of species s expected in H hours: rate per recorded hour in the same
         calendar month at the points within RADIUS_KM, blended with the rate of the whole
         database (which counts as PRIOR_HOURS of recording, so a place without neighbours
         falls back to it); never less than what this location has already shown
    n_s  segments of s that the neighbourhood already has: verified random ones, and every
         one cut by this rule whether verified yet or not
    w_s  need: (RARE_FACTOR for Red Book species, else 1) * max(MIN_NEED, 1 - n_s / ENOUGH)

    p_s = g * min(1, k * w_s / N_s),   k such that  sum(min(N_s, k * w_s)) = B
    g   = min(1, max(0, 2 - C / B)),   C = segments cut by this rule in the last window

A common species gets a tiny threshold, a rare one a large one, and k * w_s segments a window
each. ``species.audio_verify_percent`` overrides p_s for one species (0 = never).
At most CAP_SHARES * k * w_s segments of a species per location and month of recording.

Pure functions first, reading pam_db below. Design and simulations: WORKLOG 2026-12-26 (biomon).
"""
import math
import random
import time
from collections import Counter, defaultdict

from sqlalchemy import text

from . import pam_settings

HISTORY_SECONDS = 6 * 3600     # monthly rates of the whole database: seconds to read, change slowly
TIME_ZONE = 'Europe/Kyiv'
RARE_CODES = ('extinct', 'extinct_in_wild', 'endangered', 'vulnerable', 'rare')

_history = {}                  # (database, month) -> (read_at, hours by location, detections by location)


# ── pure ────────────────────────────────────────────────────────────────────

def distance_km(a, b):
    """Between (lat, lon) pairs; flat-earth formula, exact enough for tens of kilometres."""
    x = math.radians(b[1] - a[1]) * math.cos(math.radians((a[0] + b[0]) / 2))
    return 6371.0 * math.hypot(x, math.radians(b[0] - a[0]))


def need(count, rare, rules):
    return ((rules['rare_factor'] if rare else 1.0)
            * max(rules['min_need'], 1.0 - count / rules['enough']))


def month_in_season(month, start, end):
    """Whether a calendar month touches a season given as 'MM-DD' strings (may run over New Year)."""
    days = [f'{month:02d}-{d:02d}' for d in range(1, 32)]
    return any(start <= d <= end if start <= end else d >= start or d <= end for d in days)


def share_unit(expected, weights, budget):
    """k: segments per window for a species with weight 1, so that all together make ``budget``."""
    low, high = 0.0, float(budget) + 1.0
    if sum(min(expected[s], high * weights[s]) for s in expected) <= budget:
        return high                                      # fewer detections than the verifiers can take
    for _ in range(60):
        mid = (low + high) / 2
        if sum(min(expected[s], mid * weights[s]) for s in expected) < budget:
            low = mid
        else:
            high = mid
    return high


def brake(cut_recently, budget):
    return min(1.0, max(0.0, 2.0 - cut_recently / budget))


def thresholds(expected, weights, budget, cut_recently=0):
    """({species: probability}, {species: share per window}); species with 0 expected are left out."""
    expected = {s: n for s, n in expected.items() if n > 0}
    k = share_unit(expected, weights, budget)
    g = brake(cut_recently, budget)
    return ({s: g * min(1.0, k * weights[s] / n) for s, n in expected.items()},
            {s: k * weights[s] for s in expected})


def draw(candidates, probability, room, rng=None):
    """The candidates whose number came up: rows with ``selection_probability``.

    ``room``: {species: how many more may be cut}; a species not named has no limit."""
    rng = rng or random.Random()
    hits = [{**c, 'selection_probability': probability[c['species_id']]} for c in candidates
            if rng.random() < probability.get(c['species_id'], 0.0)]
    rng.shuffle(hits)                                    # the limit must not favour early files
    left, kept = dict(room), []
    for row in hits:
        if left.get(row['species_id'], 1) > 0:
            kept.append(row)
            if row['species_id'] in left:
                left[row['species_id']] -= 1
    return sorted(kept, key=lambda r: (r['recording_id'], r['start_s'] or 0, r['detection_id']))


# ── reading pam_db ──────────────────────────────────────────────────────────

def month_history(conn, month):
    """(hours by location, {location: Counter of detections}) of a calendar month, all years."""
    key = (str(conn.engine.url), month)
    hit = _history.get(key)
    if hit and time.monotonic() - hit[0] < HISTORY_SECONDS:
        return hit[1], hit[2]
    args = {'m': month, 'tz': TIME_ZONE}
    where = "EXTRACT(month FROM r.datetime_start AT TIME ZONE :tz) = :m"
    hours = {r[0]: float(r[1] or 0) for r in conn.execute(text(
        f'SELECT r.location_id, sum(r.duration_minutes) / 60 FROM recordings r WHERE {where} GROUP BY 1'),
        args)}
    found = defaultdict(Counter)
    for location_id, species_id, n in conn.execute(text(f"""
            SELECT r.location_id, d.species_id, count(*)
            FROM detections d JOIN recordings r ON r.recording_id = d.recording_id
            JOIN species s ON s.species_id = d.species_id
            WHERE {where} AND d.confidence >= s.audio_min_confidence GROUP BY 1, 2"""), args):
        found[location_id][species_id] = n
    _history[key] = (time.monotonic(), hours, found)
    return hours, found


def neighbours(conn, location_id, radius_km):
    """Ids of the locations within ``radius_km``, the location itself included."""
    points = {r[0]: (float(r[1]), float(r[2])) for r in conn.execute(text(
        'SELECT location_id, lat, lon FROM locations WHERE lat IS NOT NULL AND lon IS NOT NULL'))}
    here = points.get(location_id)
    near = {i for i, p in points.items() if distance_km(here, p) <= radius_km} if here else set()
    return sorted(near | {location_id})


def pace(conn, rules):
    """What does not depend on the place: votes, budget, segments cut, hours of audio, brake."""
    days = {'d': int(rules['window_days'])}
    votes = conn.execute(text('SELECT count(*) FROM segment_verifications '
                              'WHERE verified_at > now() - make_interval(days => :d)'), days).scalar()
    cut = conn.execute(text('SELECT count(*) FROM segments WHERE selection_probability IS NOT NULL '
                            'AND upload_date > now() - make_interval(days => :d)'), days).scalar()
    hours = float(conn.execute(text(
        'SELECT COALESCE(sum(duration_s), 0) / 3600 FROM audio_uploads '
        'WHERE uploaded_at > now() - make_interval(days => :d)'), days).scalar())
    budget = min(rules['budget_max'], max(rules['budget_min'], votes * rules['budget_per_vote']))
    return {'votes': votes, 'cut_recently': cut, 'uploaded_hours': hours,
            'hours': max(rules['min_hours'], hours), 'budget': budget, 'brake': brake(cut, budget)}


def place(conn, location_id, month, rules=None):
    """Thresholds for one location and calendar month of recording.

    ``rules``: coefficients to try instead of the saved ones (the estimate on the settings page).
    Returns pace() and {'probability', 'room', 'share', 'expected', 'have', 'rare', 'fixed'} by species."""
    rules = rules or pam_settings.segment_rates(conn)
    now = pace(conn, rules)
    species = {r[0]: r for r in conn.execute(text(
        'SELECT species_id, redbook2021, audio_verify_percent, audio_season_from, audio_season_to '
        'FROM species'))}
    rare = {s for s, r in species.items() if r[1] in RARE_CODES}
    fixed = {s: float(r[2]) / 100 for s, r in species.items() if r[2] is not None}
    near = neighbours(conn, location_id, rules['radius_km'])
    hours, found = month_history(conn, month)
    all_hours, near_hours = sum(hours.values()), sum(hours.get(i, 0) for i in near)
    everywhere, nearby = Counter(), Counter()
    for i, counts in found.items():
        everywhere.update(counts)
        if i in near:
            nearby.update(counts)
    args = {'l': location_id, 'm': month, 'tz': TIME_ZONE, 'd': int(rules['window_days'])}
    seen = {r[0]: r[1] for r in conn.execute(text("""
        SELECT d.species_id, count(*) FROM audio_uploads u
        JOIN detections d ON d.recording_id = u.recording_id
        JOIN species s ON s.species_id = d.species_id
        WHERE u.location_id = :l AND u.uploaded_at > now() - make_interval(days => :d)
          AND EXTRACT(month FROM u.recorded_at AT TIME ZONE :tz) = :m
          AND d.confidence >= s.audio_min_confidence GROUP BY 1"""), args)}
    expected, prior = {}, rules['prior_hours']
    for s in (everywhere.keys() | seen.keys()) & species.keys():
        if s not in seen and not month_in_season(month, species[s][3], species[s][4]):
            continue                                     # the server drops it: it must not take budget
        base = everywhere[s] / all_hours if all_hours else 0.0
        rate = (nearby[s] + base * prior) / (near_hours + prior)
        expected[s] = max(rate * now['hours'], seen.get(s, 0))
    have = {r[0]: r[1] for r in conn.execute(text("""
        SELECT sg.species_id, count(*) FROM segments sg JOIN recordings r ON r.recording_id = sg.recording_id
        WHERE r.location_id = ANY(:near) AND sg.selection_method = 'random'
          AND (sg.status <> 'pending' OR sg.selection_probability IS NOT NULL) GROUP BY 1"""),
        {'near': near})}
    mine = {r[0]: r[1] for r in conn.execute(text("""
        SELECT sg.species_id, count(*) FROM segments sg JOIN recordings r ON r.recording_id = sg.recording_id
        WHERE r.location_id = :l AND sg.selection_probability IS NOT NULL
          AND sg.upload_date > now() - make_interval(days => :d)
          AND EXTRACT(month FROM r.datetime_start AT TIME ZONE :tz) = :m GROUP BY 1"""), args)}
    automatic = {s: n for s, n in expected.items() if s not in fixed}
    weights = {s: need(have.get(s, 0), s in rare, rules) for s in automatic}
    probability, share = thresholds(automatic, weights, now['budget'], now['cut_recently'])
    room = {s: max(1, round(rules['cap_shares'] * q)) - mine.get(s, 0) for s, q in share.items()}
    return {**now, 'probability': {**probability, **fixed}, 'room': room, 'share': share,
            'expected': expected, 'have': have, 'rare': rare, 'fixed': set(fixed), 'neighbours': len(near)}
