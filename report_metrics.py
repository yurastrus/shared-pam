# SPDX-License-Identifier: AGPL-3.0-only
"""Pure arithmetic of the PAM report: presence, share, distances, year windows.

No database and no Flask here, so every rule can be tested on plain numbers.

* A species is **present** at a recorder when it was detected on at least
  ``MIN_PRESENCE_DAYS`` days, or a verifier confirmed it at least once. One
  burst of misclassifications is therefore not a location.
* The **share** of recorders counts only recorders that worked at least
  ``MIN_EFFORT_DAYS`` days; below ``MIN_RECORDERS`` of them there is no share.
* **Distances** are great-circle, between the points given by the caller. A
  caller whose reader may see only shifted coordinates passes the shifted ones,
  otherwise the distances would give the true points away (coord_privacy.py).
* **Intervals** resample recorders, not days: recorders are what differs
  between years, so a year with four of them gets a wide interval.
"""
import calendar
import math
from datetime import date

MIN_PRESENCE_DAYS = 2
MIN_EFFORT_DAYS = 10
MIN_RECORDERS = 5
# A year with less than this part of the best year's recorder-days is marked.
LOW_EFFORT_FRACTION = 0.25
N_BOOT = 1000
EARTH_RADIUS_KM = 6371.0088


# ─── Distribution ─────────────────────────────────────────────────────────────

def is_present(n_days, n_confirmed_days):
    return n_confirmed_days >= 1 or n_days >= MIN_PRESENCE_DAYS


def share(present_ids, effort_days):
    """(share 0..1 or None, recorders with the species, recorders counted).

    ``effort_days``: {location id: recorder-days}. Both parts of the fraction
    hold only recorders with enough effort.
    """
    eligible = {lid for lid, n in effort_days.items() if n >= MIN_EFFORT_DAYS}
    k = len(eligible & set(present_ids))
    n = len(eligible)
    return (k / n if n >= MIN_RECORDERS else None), k, n


def haversine_km(a, b):
    """Great-circle distance between two (lat, lon) points."""
    lat1, lon1, lat2, lon2 = (math.radians(float(v)) for v in (*a, *b))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(h)))


def distances(points):
    """Nearest-neighbour min / mean / max and the largest distance of any two, km.

    None for fewer than two points: a single location has no distance.
    """
    points = list(points)
    if len(points) < 2:
        return None
    nearest = [math.inf] * len(points)
    largest = 0.0
    for i in range(len(points)):
        for j in range(i + 1, len(points)):
            d = haversine_km(points[i], points[j])
            nearest[i] = min(nearest[i], d)
            nearest[j] = min(nearest[j], d)
            largest = max(largest, d)
    return {'n': len(points), 'min': min(nearest), 'mean': sum(nearest) / len(nearest),
            'max': max(nearest), 'largest': largest}


# ─── The same window in other years ───────────────────────────────────────────

def _shift(d, years, end=False):
    """``d`` moved by whole years. The end of February stays the end of February."""
    y = d.year + years
    last = calendar.monthrange(y, d.month)[1]
    if d.month == 2 and (d.day > last or (end and d.day == calendar.monthrange(d.year, 2)[1])):
        return date(y, 2, last)
    return date(y, d.month, d.day)


def window_label(start, end):
    """'2026', or '2025/26' for a season that crosses New Year."""
    return str(start.year) if start.year == end.year else f'{start.year}/{end.year % 100:02d}'


def year_windows(start, end, first_year, today=None):
    """The report window and the same window of earlier years, oldest first.

    A window still running is cut at ``today`` in every year, so half a season
    is compared with the same half. None when the period is longer than a year:
    its windows would overlap.
    """
    if today is not None and start <= today < end:
        end = today
    if _shift(end, -1, end=True) >= start:
        return None
    out = []
    back = 0
    while start.year - back >= first_year:
        s, e = _shift(start, -back), _shift(end, -back, end=True)
        out.append({'start': s, 'end': e, 'label': window_label(s, e)})
        back += 1
    return out[::-1]


# ─── Rate with an interval ────────────────────────────────────────────────────

class Bootstrap:
    """Detection days per 100 recorder-days with a 95 % interval over recorders.

    One instance per year: every species is resampled over the same draws.
    """

    def __init__(self, effort_days, seed=20261231, n_boot=N_BOOT):
        import numpy as np
        self.np = np
        self.ids = sorted(effort_days)
        self.effort = np.array([effort_days[i] for i in self.ids], float)
        self.idx = None
        if len(self.ids) >= MIN_RECORDERS:
            rng = np.random.default_rng(seed)
            self.idx = rng.integers(0, len(self.ids), size=(n_boot, len(self.ids)))
            self.effort_sums = self.effort[self.idx].sum(axis=1)

    def rate(self, days_by_location):
        """(rate, low, high); the interval is None with too few recorders."""
        total = self.effort.sum()
        if total <= 0:
            return None, None, None
        days = self.np.array([days_by_location.get(i, 0) for i in self.ids], float)
        rate = 100.0 * days.sum() / total
        if self.idx is None:
            return rate, None, None
        boot = 100.0 * days[self.idx].sum(axis=1) / self.effort_sums
        lo, hi = self.np.percentile(boot, [2.5, 97.5])
        if not days.sum():
            # Resampling zeros gives [0, 0], as if absence were certain. The usual
            # 95 % bound for zero events in n trials is 3 / n.
            hi = 300.0 / total
        return rate, float(lo), float(hi)


def change(now, before):
    """'higher' / 'lower' when the two intervals do not overlap, 'within' when they do,
    None when either has no interval. Arguments: (rate, low, high)."""
    if now[1] is None or before[1] is None:
        return None
    if now[1] > before[2]:
        return 'higher'
    if now[2] < before[1]:
        return 'lower'
    return 'within'
