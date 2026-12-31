# SPDX-License-Identifier: AGPL-3.0-only
"""Classifier score a species needs to enter the PAM report.

One threshold for every species is a compromise: a corncrake scored 0.6 is a
corncrake, a fire-bellied toad scored 0.99 may not be. Where verification has
shown the score at which 95 % of detections are right (``evaluation.
p0_95_threshold``, recalculated weekly), the report uses it; every other species
keeps the threshold from the page.

* Only the *current* evaluation counts. A newer calculation that found no such
  score withdraws the older one.
* Not below ``OWN_MIN``. The votes come from a few places where the species is
  common; at places without votes low scores are noise. On RSNR 2026 the great
  reed warbler has 0.10 by the votes, and at 0.10 it "occurs" at 18 forest
  recorders with one to five detections a season.
* ``checked`` counts verdicts at or above the score in use, so the report can
  mark species that listening has shown to be mostly wrong.
"""
from sqlalchemy import text

from . import gap_analysis as ga

OWN_MIN = 0.50
OWN_MAX = 0.99
MIN_VOTES = 50           # verified detections behind a species' own threshold
MIN_CHECKED = 20         # verdicts needed to call a species unreliable
UNRELIABLE_BELOW = 0.5   # share confirmed
HALF_STEP = 0.5 * 10 ** -ga.SCORE_DECIMALS


def usable(value, votes):
    """Threshold for the report from an evaluation row, or None."""
    if value is None or not 0 < float(value) < 1 or (votes or 0) < MIN_VOTES:
        return None
    return round(min(OWN_MAX, max(OWN_MIN, float(value))), 2)


def load(conn):
    """{species_id: own threshold} for the reference score (``detections.confidence``)."""
    rows = conn.execute(text("""
        SELECT e.species_id, e.p0_95_threshold, e.logistic_n_samples
        FROM evaluation e JOIN models m ON m.model_id = e.model_id
        WHERE e.is_current AND m.conf_column = 'confidence' AND e.p0_95_threshold IS NOT NULL
    """)).fetchall()
    own = {int(sid): usable(value, votes) for sid, value, votes in rows}
    return {sid: v for sid, v in own.items() if v is not None}


def filter_sql(own, score_sql='d.confidence', score_filter_sql='d.confidence >= :confidence'):
    """(predicate, params): the page's predicate, with own thresholds where they exist."""
    if not own:
        return score_filter_sql, {}
    ids = sorted(own)
    mine = 'd.species_id = ANY(CAST(:own_ids AS int[]))'
    return (f"((NOT {mine} AND ({score_filter_sql})) OR ({mine} AND {score_sql} >= "
            "(CAST(:own_thr AS float8[]))[array_position(CAST(:own_ids AS int[]), d.species_id)]))",
            {'own_ids': ids, 'own_thr': [own[i] - HALF_STEP for i in ids]})


def checked(conn, threshold, own):
    """{species_id: (confirmed, checked)} over all verdicts at the scores in use.

    Verdicts of all institutions together: how often a classifier is right about
    a species is a property of the species, and one institution has too few.
    """
    predicate, params = filter_sql(own)
    return {int(sid): (int(k), int(n)) for sid, k, n in conn.execute(text(f"""
        SELECT d.species_id, COUNT(*) FILTER (WHERE dvm.verification_result = 1), COUNT(*)
        FROM detection_verification_map dvm JOIN detections d ON d.detection_id = dvm.detection_id
        WHERE dvm.verification_result IN (0, 1) AND {predicate}
        GROUP BY 1
    """), dict(params, confidence=threshold - HALF_STEP)).fetchall()}


def unreliable(counts):
    """Whether most checked detections of a species were wrong; ``counts``: (confirmed, checked)."""
    return bool(counts) and counts[1] >= MIN_CHECKED and counts[0] < UNRELIABLE_BELOW * counts[1]
