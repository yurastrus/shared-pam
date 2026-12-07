# SPDX-License-Identifier: AGPL-3.0-only
"""People's records per species for the weighted closing rule (consensus.py).

The table ``pam_verifier_weights`` (migration 0012) holds (user, species, n,
confirmed) for every person and species, graded against the other people of
each segment (consensus.grade_votes). The trigger update_segment_stats turns
the rows into weights at every vote. The table is rebuilt as a whole:
  - by itself, in a background thread, when the newest row is older than
    MAX_AGE_HOURS (checked at most every few minutes per process, after a
    vote; a Postgres advisory lock lets only one worker run it);
  - by the admin button on /<lang>/pam/admin/verifier-weights;
  - by scripts/init_pam_weighted_consensus.py --apply (first fill).

While the table is empty the trigger applies the 2/3 majority rule, so an
installation that has not filled it keeps working exactly as before.
Port of camera_traps/verifier_weights.py (copies are independent).
"""
import threading
import time
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import text

from .consensus import grade_votes

TABLE = 'pam_verifier_weights'
LOCK_KEY = 72_310_518          # arbitrary, constant; CT uses 72_310_517
REFRESH_CHECK_EVERY = 600      # seconds between staleness checks per process
MAX_AGE_HOURS = 24

VOTES_SQL = """
SELECT sv.segment_id, s.species_id, sv.user_id, sv.verification_result
FROM segment_verifications sv
JOIN segments s ON s.id = sv.segment_id
WHERE sv.verification_result IN (0, 1)
  AND s.status IN ('pending', 'completed', 'archived')
"""

_refresh_state = {'checked_at': 0.0, 'running': False}
_refresh_lock = threading.Lock()


def table_ready(conn):
    try:
        return conn.execute(text('SELECT to_regclass(:t)'), {'t': TABLE}).scalar() is not None
    except Exception:
        return False


def segment_votes(conn, where_sql='', params=None):
    """{segment_id: (species_id, {user_id: 0/1})} for yes/no votes."""
    sql = VOTES_SQL + (f' AND {where_sql}' if where_sql else '')
    out = {}
    for seg, sp, user_id, v in conn.execute(text(sql), params or {}):
        out.setdefault(seg, (sp, {}))[1][user_id] = v
    return out


def compute(conn):
    """{(user_id, species_id): (n, confirmed)} from every graded vote."""
    return grade_votes(segment_votes(conn).values())


def records(conn):
    """[(user_id, species_id, n, confirmed)], empty without the table."""
    if not table_ready(conn):
        return []
    return conn.execute(text(f'SELECT user_id, species_id, n, confirmed FROM {TABLE}')).fetchall()


def refresh(engine):
    """Rebuild the table in one transaction. Returns the row count, or None
    when another worker holds the lock (it is doing the same job)."""
    with engine.begin() as conn:
        got = conn.execute(text('SELECT pg_try_advisory_xact_lock(:k)'), {'k': LOCK_KEY}).scalar()
        if not got:
            return None
        graded = compute(conn)
        now = datetime.now()
        conn.execute(text(f'DELETE FROM {TABLE}'))
        if graded:
            conn.execute(
                text(f'INSERT INTO {TABLE} (user_id, species_id, n, confirmed, updated_at) '
                     'VALUES (:u, :s, :n, :c, :t)'),
                [{'u': u, 's': s, 'n': n, 'c': c, 't': now}
                 for (u, s), (n, c) in graded.items()])
    return len(graded)


def maybe_refresh_async(engine):
    """Start a background rebuild when the table is stale. Cheap to call often.

    Only refreshes a table that already has rows: the first fill is a
    deliberate step (the init script or the admin button), because it is
    what switches the weighted rule on.
    """
    now = time.monotonic()
    with _refresh_lock:
        if _refresh_state['running'] or now - _refresh_state['checked_at'] < REFRESH_CHECK_EVERY:
            return False
        _refresh_state['checked_at'] = now
    try:
        with engine.connect() as conn:
            if not table_ready(conn):
                return False
            newest = conn.execute(text(f'SELECT MAX(updated_at) FROM {TABLE}')).scalar()
    except Exception as exc:
        current_app.logger.warning(f'pam verifier weights staleness check failed: {exc}')
        return False
    if newest is None or datetime.now() - newest < timedelta(hours=MAX_AGE_HOURS):
        return False
    return _start_refresh(engine)


def start_refresh(engine):
    """Rebuild now in the background (admin button). False if one is running."""
    with _refresh_lock:
        if _refresh_state['running']:
            return False
        _refresh_state['checked_at'] = time.monotonic()
    return _start_refresh(engine)


def refresh_running():
    return _refresh_state['running']


def _start_refresh(engine):
    app = current_app._get_current_object()

    def _run():
        with app.app_context():
            try:
                rows = refresh(engine)
                app.logger.info(f'pam verifier weights refreshed: {rows} rows')
            except Exception as exc:
                app.logger.error(f'pam verifier weights refresh failed: {exc}')
            finally:
                _refresh_state['running'] = False

    _refresh_state['running'] = True
    threading.Thread(target=_run, name='pam-verifier-weights-refresh', daemon=True).start()
    return True


def recheck_pending(engine):
    """Re-run the trigger on pending segments with >= 2 yes/no votes, so a new
    threshold or new weights apply to segments that are already waiting.
    Returns (rechecked, closed)."""
    with engine.begin() as conn:
        ids = [r[0] for r in conn.execute(text("""
            SELECT s.id FROM segments s
            WHERE s.status = 'pending'
              AND (SELECT COUNT(*) FROM segment_verifications sv
                   WHERE sv.segment_id = s.id AND sv.verification_result IN (0, 1)) >= 2
        """))]
        if not ids:
            return 0, 0
        # A no-op update fires update_segment_stats once per segment (one row each).
        conn.execute(text("""
            UPDATE segment_verifications sv SET verification_result = sv.verification_result
            WHERE sv.id IN (SELECT DISTINCT ON (segment_id) id FROM segment_verifications
                            WHERE segment_id = ANY(:ids) ORDER BY segment_id, id)
        """), {'ids': ids})
        closed = conn.execute(text(
            "SELECT COUNT(*) FROM segments WHERE id = ANY(:ids) AND status = 'completed'"),
            {'ids': ids}).scalar()
    return len(ids), closed
