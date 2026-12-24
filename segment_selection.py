# SPDX-License-Identifier: AGPL-3.0-only
"""How a segment got into the verification queue, and the automatic choice.

``segments.selection_method`` (migration 0019) separates segments drawn at
random from those picked for their benefit. Only random ones may be used to
measure the classifier's accuracy: priority picks are unusual by design.

``choose_segments`` is the pure planner for the server-side audio pipeline: how
many detections of each species to cut, and which. No I/O.
"""
import math
import random
from collections import defaultdict

RANDOM = 'random'
PRIORITY = 'priority'
WINDOW = 'window'
METHODS = (RANDOM, PRIORITY, WINDOW)

#: SQL condition for the accuracy metrics; the segments table is aliased `seg`.
METRICS_ONLY = f"seg.selection_method = '{RANDOM}'"


def clean_method(value):
    """A known method, or None (unknown: kept out of the metrics)."""
    return value if value in METHODS else None


def species_quota(detections, percent):
    """Segments to cut out of ``detections``: rounded up, so at least one.

    A rare species with ten detections still gets a segment at 1 %.
    ``percent`` 0 switches the species off.
    """
    if detections <= 0 or percent <= 0:
        return 0
    # round() first: 700 * 1.1 / 100 is 7.700000000000001 in floats.
    return min(detections, math.ceil(round(detections * float(percent) / 100, 6)))


def choose_segments(candidates, history, percent_by_species, priority_percent=100, rng=None):
    """Pick the segments of one batch; each carries its ``selection_method``.

    ``candidates`` and ``history`` are rows as ``prioritize_candidates`` takes
    them. ``priority_percent`` splits every species' quota: 100 = all by
    benefit, 0 = all random. The random part is drawn FIRST, from all
    detections of the species: drawing it from what the priority left over
    would make it a biased sample.
    """
    from .pam_gap_sampling import prioritize_candidates

    rng = rng or random.Random()
    by_species = defaultdict(list)
    for row in candidates:
        by_species[row['species_id']].append(row)

    chosen = []
    for species_id in sorted(by_species):
        rows = by_species[species_id]
        quota = species_quota(len(rows), percent_by_species[species_id])
        n_priority = math.floor(quota * float(priority_percent) / 100 + 0.5)
        drawn = rng.sample(rows, quota - n_priority)
        taken = {row['detection_id'] for row in drawn}
        chosen += [{**row, 'selection_method': RANDOM} for row in drawn]
        rest = [row for row in rows if row['detection_id'] not in taken]
        chosen += [{**row, 'selection_method': PRIORITY} for row in prioritize_candidates(
            rest, history, n_priority, balance_species=False, balance_institutions=True)]
    return chosen
