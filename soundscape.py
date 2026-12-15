# SPDX-License-Identifier: AGPL-3.0-only
"""Soundscape indices (Beta): read and merge the packed vectors of migration 0013.

The values are computed outside biomon (repository ``soundscape``) and loaded into pam_db:
per recording (5-min file) one vector per spectral index, bands of ``band_hz`` from 0 Hz up to
the file's Nyquist frequency. Everything stored is a mean with its count, so any subset of
locations x dates x hours merges exactly; the merge rule per index is ``combine``.

This module only reads. Charts work from a per-location *accumulator*: weighted sums and counts
per (index, hour of day, band), filled from the ``month_hour`` aggregates for whole months and
from the per-recording rows for partial months at the ends of the date range.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np
from sqlalchemy import text

HOURS = 24
STRIP_MAX_DAYS = 31
SERIES_MAX_ROWS = 20000          # location-days read from per-recording rows for one series

# Indices shown in the picker (stored ones plus PMN, computed as psd - bgn).
PMN = 'pmn'


@dataclass(frozen=True)
class IndexDef:
    index_id: int
    code: str
    kind: str
    storage: str
    scale: float
    offset: float
    unit: str
    combine: str
    title_uk: str
    title_en: str

    def title(self, lang):
        return (self.title_en if lang == 'en' and self.title_en else self.title_uk) or self.code


@dataclass
class Registry:
    feature_set_id: int
    band_hz: float
    by_code: dict

    def get(self, code):
        return self.by_code.get(code)


def tables_ready(conn) -> bool:
    return bool(conn.execute(text("SELECT to_regclass('soundscape_values') IS NOT NULL")).scalar())


def load_registry(conn) -> Registry | None:
    """Newest feature set that has data, with its indices."""
    row = conn.execute(text("""
        SELECT fs.feature_set_id, fs.band_hz FROM soundscape_feature_sets fs
        WHERE EXISTS (SELECT 1 FROM soundscape_days d WHERE d.feature_set_id = fs.feature_set_id)
        ORDER BY fs.feature_set_id DESC LIMIT 1
    """)).fetchone()
    if not row:
        return None
    rows = conn.execute(text("""
        SELECT index_id, code, kind, storage, value_scale, value_offset, coalesce(unit, '') AS unit,
               combine, coalesce(title_uk, code) AS title_uk, coalesce(title_en, code) AS title_en
        FROM soundscape_indices WHERE feature_set_id = :fs ORDER BY index_id
    """), {'fs': row.feature_set_id}).fetchall()
    defs = {r.code: IndexDef(r.index_id, r.code, r.kind, r.storage, float(r.value_scale),
                             float(r.value_offset), r.unit, r.combine, r.title_uk, r.title_en) for r in rows}
    return Registry(row.feature_set_id, float(row.band_hz), defs)


# ---------------------------------------------------------------- codec (same as soundscape.pamdb)
def decode_flat(blob, d: IndexDef) -> np.ndarray:
    blob = bytes(blob)
    if d.storage == 'f4':
        return np.frombuffer(blob, dtype='<f4').astype(np.float64)
    top = 255 if d.storage == 'u1' else 65535
    q = np.frombuffer(blob, dtype='u1' if d.storage == 'u1' else '<u2')
    v = d.offset + d.scale * q.astype(np.float64)
    v[q == top] = np.nan
    return v


def decode(blob, d: IndexDef, n_bands) -> np.ndarray:
    """(n, max_bands) NaN-padded for spectral (n_bands: list per recording or one int), (n,) for scalar."""
    v = decode_flat(blob, d)
    if d.kind == 'scalar':
        return v
    if isinstance(n_bands, (int, np.integer)):
        return v.reshape(-1, int(n_bands))
    n_bands = [int(n) for n in n_bands]
    out = np.full((len(n_bands), max(n_bands)), np.nan)
    pos = 0
    for i, n in enumerate(n_bands):
        out[i, :n] = v[pos:pos + n]
        pos += n
    return out


def to_lin(x, how):
    return np.power(10.0, x / 10.0) if how == 'power_mean' else x


def from_lin(x, how):
    with np.errstate(divide='ignore', invalid='ignore'):
        return 10.0 * np.log10(x) if how == 'power_mean' else x


# ---------------------------------------------------------------- accumulators
class Acc:
    """Weighted sums and counts per (hour, band) for one location and one index."""

    def __init__(self, width):
        self.s = np.zeros((HOURS, width))
        self.n = np.zeros((HOURS, width))

    def grow(self, width):
        if width > self.s.shape[1]:
            pad = width - self.s.shape[1]
            self.s = np.pad(self.s, ((0, 0), (0, pad)))
            self.n = np.pad(self.n, ((0, 0), (0, pad)))

    def add(self, hour_rows, means, counts, how):
        """Add means (k, w) with counts (k,) at hours (k,)."""
        self.grow(means.shape[1])
        ok = ~np.isnan(means)
        w = np.where(ok, np.asarray(counts, dtype=np.float64)[:, None], 0.0)
        lin = np.where(ok, to_lin(means, how), 0.0)
        np.add.at(self.s, (hour_rows, slice(None, means.shape[1])), lin * w)
        np.add.at(self.n, (hour_rows, slice(None, means.shape[1])), w)


def _month_starts(start: date, end: date):
    m = start.replace(day=1)
    while m <= end:
        nxt = (m.replace(day=28) + timedelta(days=4)).replace(day=1)
        yield m, nxt
        m = nxt


def split_range(start: date, end: date):
    """(whole months, partial day ranges) covering [start, end]."""
    whole, partial = [], []
    for m, nxt in _month_starts(start, end):
        last = nxt - timedelta(days=1)
        if start <= m and last <= end:
            whole.append(m)
        else:
            partial.append((max(m, start), min(last, end)))
    return whole, partial


def accumulate(conn, reg: Registry, loc_ids, start: date, end: date, codes) -> dict:
    """{(location_id, code): Acc} for the subset. Hours are the recorder's local hour."""
    defs = [reg.get(c) for c in codes if reg.get(c) and reg.get(c).kind == 'spectral']
    accs: dict = {}
    if not loc_ids or not defs:
        return accs
    by_id = {d.index_id: d for d in defs}
    whole, partial = split_range(start, end)
    if whole:
        rows = conn.execute(text("""
            SELECT location_id, index_id, n_bands, n, v FROM soundscape_aggregates
            WHERE kind = 'month_hour' AND location_id = ANY(:locs) AND index_id = ANY(:ids)
              AND period_start = ANY(:months)
        """), {'locs': list(loc_ids), 'ids': list(by_id), 'months': whole}).fetchall()
        for r in rows:
            d = by_id[r.index_id]
            m = decode(r.v, d, r.n_bands)
            acc = accs.setdefault((r.location_id, d.code), Acc(r.n_bands))
            acc.add(np.arange(HOURS), m, np.asarray(r.n, dtype=np.float64), d.combine)
    for d0, d1 in partial:
        days = conn.execute(text("""
            SELECT location_id, day, minute_of_day, n_bands FROM soundscape_days
            WHERE feature_set_id = :fs AND location_id = ANY(:locs) AND day BETWEEN :d0 AND :d1
        """), {'fs': reg.feature_set_id, 'locs': list(loc_ids), 'd0': d0, 'd1': d1}).fetchall()
        meta = {(r.location_id, r.day): r for r in days}
        if not meta:
            continue
        rows = conn.execute(text("""
            SELECT location_id, day, index_id, v FROM soundscape_values
            WHERE location_id = ANY(:locs) AND index_id = ANY(:ids) AND day BETWEEN :d0 AND :d1
        """), {'locs': list(loc_ids), 'ids': list(by_id), 'd0': d0, 'd1': d1}).fetchall()
        for r in rows:
            dm = meta.get((r.location_id, r.day))
            if dm is None:
                continue
            d = by_id[r.index_id]
            m = decode(r.v, d, list(dm.n_bands))
            hours = np.asarray(dm.minute_of_day, dtype=int) // 60
            acc = accs.setdefault((r.location_id, d.code), Acc(m.shape[1]))
            acc.add(hours, m, np.ones(len(hours)), d.combine)
    return accs


def band_slice(band_hz, width, f_lo, f_hi):
    """Band indices whose centre lies in [f_lo, f_hi] Hz."""
    centres = (np.arange(width) + 0.5) * band_hz
    return np.where((centres >= f_lo) & (centres <= f_hi))[0]


def merged(accs, loc_ids, code, how, width):
    """Mean (24, width) over the given locations, and counts (24, width)."""
    s = np.zeros((HOURS, width))
    n = np.zeros((HOURS, width))
    for loc in loc_ids:
        a = accs.get((loc, code))
        if a is None:
            continue
        a.grow(width)
        s[:, :a.s.shape[1]] += a.s[:, :width]
        n[:, :a.n.shape[1]] += a.n[:, :width]
    with np.errstate(invalid='ignore', divide='ignore'):
        mean = from_lin(s / n, how)
    return np.where(n > 0, mean, np.nan), n


def diel_matrix(accs, reg, loc_ids, code, width):
    """(24, width) diel spectrum of one index (PMN = psd - bgn) and recordings per hour."""
    if code == PMN:
        psd, n = merged(accs, loc_ids, 'psd', 'power_mean', width)
        bgn, _ = merged(accs, loc_ids, 'bgn', 'mean', width)
        return psd - bgn, n
    d = reg.get(code)
    return merged(accs, loc_ids, code, d.combine, width)


def hourly_lines(accs, reg, loc_ids, width, f_lo, f_hi):
    """Per hour: band level (psd power mean in range), NDSI, ADI in range, and activity."""
    psd, n = merged(accs, loc_ids, 'psd', 'power_mean', width)
    act, _ = merged(accs, loc_ids, 'act', 'mean', width)
    bands = band_slice(reg.band_hz, width, f_lo, f_hi)
    out = {'level': [], 'ndsi': [], 'adi': [], 'act': [], 'n': []}
    centres = (np.arange(width) + 0.5) * reg.band_hz
    a_mask = (centres >= 1000) & (centres < 2000)
    b_mask = (centres >= 2000) & (centres < 11000)
    for h in range(HOURS):
        p = np.power(10.0, psd[h] / 10.0)
        has = bool(np.isfinite(p[bands]).any()) if bands.size else False
        out['n'].append(int(n[h].max()) if n.size else 0)
        if not has:
            for k in ('level', 'ndsi', 'adi', 'act'):
                out[k].append(None)
            continue
        out['level'].append(_r(10 * np.log10(np.nanmean(p[bands]))))
        a, b = np.nansum(p[a_mask]), np.nansum(p[b_mask])
        out['ndsi'].append(_r((b - a) / (b + a), 3) if (a + b) > 0 else None)
        out['adi'].append(_r(_adi(act[h], centres, f_lo, f_hi), 3))
        out['act'].append(_r(np.nanmean(act[h][bands]), 3))
    return out


def _adi(act_row, centres, f_lo, f_hi, step=1000.0):
    edges = np.arange(np.floor(f_lo / step) * step, f_hi + step, step)
    parts = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        m = (centres >= max(lo, f_lo)) & (centres < min(hi, f_hi))
        if m.any() and np.isfinite(act_row[m]).any():
            parts.append(np.nanmean(act_row[m]))
    parts = np.asarray(parts)
    if parts.size < 2 or parts.sum() <= 0:
        return np.nan
    q = parts / parts.sum()
    q = q[q > 0]
    # Shannon entropy over 1 kHz bins divided by its maximum: 0..1 whatever the frequency range,
    # so it shares the 0..1 axis with ACT and NDSI.
    return float(-(q * np.log(q)).sum() / np.log(parts.size))


def location_values(accs, reg, loc_ids, code, width, f_lo, f_hi, h_lo, h_hi):
    """One value per location: the index over the frequency and hour ranges (mean, merge rule)."""
    bands = band_slice(reg.band_hz, width, f_lo, f_hi)
    hours = hour_list(h_lo, h_hi)
    out = {}
    for loc in loc_ids:
        m, n = diel_matrix(accs, reg, [loc], code, width)
        sub_m = m[np.ix_(hours, bands)]
        sub_n = n[np.ix_(hours, bands)]
        ok = np.isfinite(sub_m) & (sub_n > 0)
        if not ok.any():
            continue
        how = 'mean' if code == PMN else reg.get(code).combine
        lin = to_lin(np.where(ok, sub_m, 0.0), how)
        val = from_lin((lin * sub_n * ok).sum() / (sub_n * ok).sum(), how)
        out[loc] = {'value': _r(val, 3), 'n': int(sub_n.max(axis=1).sum())}
    return out


def hour_list(h_lo, h_hi):
    """Hours from h_lo up to h_hi (exclusive); wraps over midnight when h_lo > h_hi."""
    h_lo, h_hi = int(h_lo) % 24, int(h_hi)
    if h_hi == 24 and h_lo == 0:
        return list(range(24))
    h_hi %= 24
    if h_lo < h_hi:
        return list(range(h_lo, h_hi))
    return list(range(h_lo, 24)) + list(range(0, h_hi))


def series(conn, reg, loc_ids, start, end, code, f_lo, f_hi, h_lo, h_hi):
    """Per day value of the index over the subset (frequency and hour ranges)."""
    width_rows = conn.execute(text("""
        SELECT max(n_bands) FROM soundscape_aggregates WHERE kind = 'day' AND location_id = ANY(:locs)
          AND period_start BETWEEN :s AND :e
    """), {'locs': list(loc_ids), 's': start, 'e': end}).scalar()
    if not width_rows:
        return []
    width = int(width_rows)
    bands = band_slice(reg.band_hz, width, f_lo, f_hi)
    codes = ['psd', 'bgn'] if code == PMN else [code]
    defs = [reg.get(c) for c in codes]
    all_hours = len(hour_list(h_lo, h_hi)) == 24
    per_day: dict = {}
    if all_hours:
        rows = conn.execute(text("""
            SELECT period_start AS day, index_id, n_bands, n, v FROM soundscape_aggregates
            WHERE kind = 'day' AND location_id = ANY(:locs) AND index_id = ANY(:ids)
              AND period_start BETWEEN :s AND :e
        """), {'locs': list(loc_ids), 'ids': [d.index_id for d in defs], 's': start, 'e': end}).fetchall()
        for r in rows:
            d = next(x for x in defs if x.index_id == r.index_id)
            m = decode(r.v, d, r.n_bands)[0]
            _series_add(per_day, r.day, d, m, float(r.n[0]), width, d is defs[0])
    else:
        hours = set(hour_list(h_lo, h_hi))
        n_rows = conn.execute(text("""
            SELECT count(*) FROM soundscape_days WHERE feature_set_id = :fs AND location_id = ANY(:locs)
              AND day BETWEEN :s AND :e
        """), {'fs': reg.feature_set_id, 'locs': list(loc_ids), 's': start, 'e': end}).scalar()
        if n_rows > SERIES_MAX_ROWS:
            raise ValueError('too_many_rows')
        meta = {(r.location_id, r.day): r for r in conn.execute(text("""
            SELECT location_id, day, minute_of_day, n_bands FROM soundscape_days
            WHERE feature_set_id = :fs AND location_id = ANY(:locs) AND day BETWEEN :s AND :e
        """), {'fs': reg.feature_set_id, 'locs': list(loc_ids), 's': start, 'e': end}).fetchall()}
        rows = conn.execute(text("""
            SELECT location_id, day, index_id, v FROM soundscape_values
            WHERE location_id = ANY(:locs) AND index_id = ANY(:ids) AND day BETWEEN :s AND :e
        """), {'locs': list(loc_ids), 'ids': [d.index_id for d in defs], 's': start, 'e': end}).fetchall()
        for r in rows:
            dm = meta.get((r.location_id, r.day))
            if dm is None:
                continue
            d = next(x for x in defs if x.index_id == r.index_id)
            m = decode(r.v, d, list(dm.n_bands))
            sel = [i for i, mi in enumerate(dm.minute_of_day) if mi // 60 in hours]
            for i in sel:
                _series_add(per_day, r.day, d, m[i], 1.0, width, d is defs[0])
    out = []
    for day in sorted(per_day):
        vals = {}
        for d in defs:
            s, n = per_day[day].get(d.code, (None, None))
            if s is None:
                continue
            with np.errstate(invalid='ignore', divide='ignore'):
                vals[d.code] = np.where(n > 0, from_lin(s / n, d.combine), np.nan)
        if code == PMN:
            if 'psd' not in vals or 'bgn' not in vals:
                continue
            vec, how = vals['psd'] - vals['bgn'], 'mean'
        else:
            if code not in vals:
                continue
            vec, how = vals[code], reg.get(code).combine
        sub = vec[bands]
        ok = np.isfinite(sub)
        if not ok.any():
            continue
        val = from_lin(np.mean(to_lin(sub[ok], how)), how)
        out.append({'day': day.isoformat(), 'value': _r(val, 3), 'n': int(per_day[day]['_n'])})
    return out


def _series_add(per_day, day, d, vec, count, width, first):
    """Add one mean vector with its count to a day's sums; ``first`` = index that counts recordings."""
    slot = per_day.setdefault(day, {'_n': 0.0})
    s, n = slot.get(d.code, (np.zeros(width), np.zeros(width)))
    v = np.full(width, np.nan)
    k = min(width, vec.size)
    v[:k] = vec[:k]
    ok = np.isfinite(v)
    s = s + np.where(ok, to_lin(np.where(ok, v, 0.0), d.combine), 0.0) * count
    n = n + ok * count
    slot[d.code] = (s, n)
    if first:
        slot['_n'] += count


def strip(conn, reg, loc_id, start, end):
    """False-colour day strips (RGB = ACI, ENT, ACT) for one location, per recording, as uint8."""
    end = min(end, start + timedelta(days=STRIP_MAX_DAYS - 1))
    defs = [reg.get('aci'), reg.get('ent'), reg.get('act')]
    if any(d is None for d in defs):
        return {'days': []}
    meta = {r.day: r for r in conn.execute(text("""
        SELECT day, minute_of_day, n_bands, seconds FROM soundscape_days
        WHERE feature_set_id = :fs AND location_id = :loc AND day BETWEEN :s AND :e ORDER BY day
    """), {'fs': reg.feature_set_id, 'loc': loc_id, 's': start, 'e': end}).fetchall()}
    rows = conn.execute(text("""
        SELECT day, index_id, v FROM soundscape_values
        WHERE location_id = :loc AND index_id = ANY(:ids) AND day BETWEEN :s AND :e
    """), {'loc': loc_id, 'ids': [d.index_id for d in defs], 's': start, 'e': end}).fetchall()
    mats = {}
    for r in rows:
        if r.day in meta:
            d = next(x for x in defs if x.index_id == r.index_id)
            mats[(r.day, d.code)] = decode(r.v, d, list(meta[r.day].n_bands))
    # Fixed bounds (2nd-98th percentile of what is shown) keep colours comparable across days.
    bounds = {}
    for d in defs:
        allv = [m for (day, c), m in mats.items() if c == d.code]
        if allv:
            flat = np.concatenate([m.ravel() for m in allv])
            flat = flat[np.isfinite(flat)]
            bounds[d.code] = (float(np.percentile(flat, 2)), float(np.percentile(flat, 98))) if flat.size else (0, 1)
    out = []
    for day, dm in sorted(meta.items()):
        if any((day, d.code) not in mats for d in defs):
            continue
        width = max(dm.n_bands)
        chans = []
        for d in defs:
            lo, hi = bounds[d.code]
            x = np.clip((mats[(day, d.code)] - lo) / (hi - lo + 1e-12), 0, 1)
            chans.append(np.where(np.isfinite(x), np.rint(x * 254), 255).astype(np.uint8))
        rgb = np.stack(chans, axis=-1)            # (n_rec, width, 3)
        out.append({'day': day.isoformat(), 'minutes': list(dm.minute_of_day),
                    'seconds': list(dm.seconds), 'width': width,
                    'rgb': rgb.reshape(-1).tolist()})
    return {'days': out, 'band_hz': reg.band_hz,
            'max_band': max((d['width'] for d in out), default=0)}


def _r(x, nd=1):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if not np.isfinite(x) else round(x, nd)
