# SPDX-License-Identifier: AGPL-3.0-only
"""Weighted closing rule for PAM verification segments (owner's request 2026-12-07).

Port of the camera-trap rule (camera_traps/consensus.py, weighted_close),
adapted to PAM, where a segment is a BirdNET clip of ONE species and a vote
is yes (1) / no (0) / don't know (2, never counted).

  - A person's vote weighs confirmed / (n + k), separately per species:
    n = how many times they voted on that species in segments where the
    other people had a clear majority, confirmed = how many of those votes
    matched it. With k = 10 a record of 10 out of 10 weighs 0.5, so two
    newcomers never close a segment at the 1.49 threshold.
  - A segment closes when the side the majority rule picks (>= 2 votes and
    >= 2/3 one way, the rule every PAM reader of segment counts assumes)
    also leads the other side by at least THRESHOLD weighted points.
  - BirdNET's confidence is NOT a vote: it is the reason the clip exists,
    and human verdicts are the yardstick for BirdNET's own evaluation.
  - A segment already closed (completed / archived) is judged by the
    majority rule alone, so a correction that keeps the majority never
    reopens it (as in CT, where closed series are not recomputed).

The authority is the pam_db trigger update_segment_stats (migration 0012),
which every writer of votes goes through. This module is the same rule in
Python for the admin estimate, the weights refresh and the tests; the
parity test keeps the two defaults equal.
"""

WEIGHTED_THRESHOLD_DEFAULT = 1.49
EXPERIENCE_K_DEFAULT = 10.0
MAJORITY = 2.0 / 3.0
YES, NO = 1, 0


def verifier_weight(confirmed, n, k=EXPERIENCE_K_DEFAULT):
    """confirmed / (n + k): precision x n / (n + k). 0 without a record."""
    return confirmed / (n + k) if n else 0.0


def majority_decision(votes):
    """1 / 0 / None by the historical rule: >= 2 yes/no votes, >= 2/3 one way.

    ``votes``: {user_id: 0 or 1}.
    """
    total = len(votes)
    if total < 2:
        return None
    yes = sum(1 for v in votes.values() if v == YES)
    if 3 * yes >= 2 * total:
        return YES
    if 3 * yes <= total:
        return NO
    return None


def weighted_points(votes, weight_of):
    """{1: points for yes, 0: points for no}."""
    pts = {YES: 0.0, NO: 0.0}
    for user_id, v in votes.items():
        pts[v] += weight_of(user_id)
    return pts


def closing_decision(votes, weight_of=None, threshold=WEIGHTED_THRESHOLD_DEFAULT,
                     closed=False):
    """1 / 0 / None: the verdict the segment closes on, or None (keep waiting).

    ``votes``: {user_id: 0 or 1} (yes/no only; "don't know" left out).
    ``weight_of(user_id)``: that person's weight on the segment's species, or
    None for the majority rule (no weights table, or the mode switched off).
    ``closed``: the segment is already completed or archived.
    """
    side = majority_decision(votes)
    if side is None or weight_of is None or closed:
        return side
    pts = weighted_points(votes, weight_of)
    lead = pts[side] - pts[1 - side]
    return side if lead >= threshold - 1e-9 else None


def grade_votes(segments):
    """Per (user, species): (n, confirmed), graded against the other people.

    ``segments``: iterable of (species_id, {user_id: 0 or 1}), one per segment.
    A vote is graded only when the other people of the segment have a clear
    majority by head count; a tie, or nobody else, says nothing about it.
    """
    n, confirmed = {}, {}
    for species_id, votes in segments:
        if len(votes) < 2:
            continue
        total_yes = sum(1 for v in votes.values() if v == YES)
        others = len(votes) - 1
        for user_id, mine in votes.items():
            yes = total_yes - (1 if mine == YES else 0)
            no = others - yes
            if yes == no:
                continue
            truth = YES if yes > no else NO
            key = (user_id, species_id)
            n[key] = n.get(key, 0) + 1
            confirmed[key] = confirmed.get(key, 0) + (mine == truth)
    return {key: (n[key], confirmed[key]) for key in n}
