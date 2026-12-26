# SPDX-License-Identifier: AGPL-3.0-only
"""How a segment got into the verification queue, and the automatic choice.

``segments.selection_method`` (migration 0019) separates segments drawn at
random from those picked for their benefit. Only random ones may be used to
measure the classifier's accuracy: priority picks are unusual by design.

``choose_segments`` is the pure planner for the server-side audio pipeline: how
many detections of each species to cut, and which. No I/O.
"""
RANDOM = 'random'
PRIORITY = 'priority'
WINDOW = 'window'
METHODS = (RANDOM, PRIORITY, WINDOW)

#: SQL condition for the accuracy metrics; the segments table is aliased `seg`.
METRICS_ONLY = f"seg.selection_method = '{RANDOM}'"


def clean_method(value):
    """A known method, or None (unknown: kept out of the metrics)."""
    return value if value in METHODS else None
