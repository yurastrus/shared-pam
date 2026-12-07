# SPDX-License-Identifier: AGPL-3.0-only
"""Admin page: people's accuracy and weights behind the weighted closing rule.

Mirror of camera_traps/weights_routes.py for PAM (owner, 2026-12-07):
per person a summary (graded votes, agreement, separately on "yes" and on
"no"), per person x species n, confirmed, precision and the weight
confirmed / (n + k). A button rebuilds the table now (in the background);
otherwise it rebuilds itself once a day. The threshold and k are edited
here (pam_settings), "Estimate" shows what new values would change before
they are saved, and "Recheck waiting segments" applies the rule in force to
pending segments that already have two or more votes.

There is no AI factor: BirdNET's confidence is not a vote (see consensus.py).
"""
from datetime import datetime

from flask import current_app, flash, g, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import text

from app.utils.decorators import role_required

from . import pam_bp
from . import pam_settings as ps
from . import verifier_weights as vw
from .consensus import closing_decision, verifier_weight
from .domain import _
from .utils import get_pam_engine


def _people(user_ids):
    """{user_id: (login, full name)} from the main database."""
    try:
        from app.models import User
    except ImportError:
        return {}
    users = User.query.filter(User.id.in_(list(user_ids))).all() if user_ids else []
    return {u.id: (u.username, getattr(u, 'full_name', '') or '') for u in users}


def _int_arg(name):
    try:
        return int(request.args.get(name)) if request.args.get(name) else None
    except ValueError:
        return None


def _species_names(conn):
    lang = g.get('lang_code', 'uk')
    out = {}
    for sid, uk, en, sci in conn.execute(text(
            'SELECT species_id, common_name_uk, common_name_en, scientific_name FROM species')):
        out[sid] = (en if lang == 'en' else uk) or uk or en or sci or f'#{sid}'
    return out


def _side_records(conn):
    """{user_id: [n_yes, conf_yes, n_no, conf_no]}: agreement split by the
    side the person took (not stored; graded live, cheap at PAM volumes)."""
    out = {}
    for species_id, votes in vw.segment_votes(conn).values():
        if len(votes) < 2:
            continue
        total_yes = sum(votes.values())
        for user_id, mine in votes.items():
            yes = total_yes - mine
            no = len(votes) - 1 - yes
            if yes == no:
                continue
            truth = 1 if yes > no else 0
            r = out.setdefault(user_id, [0, 0, 0, 0])
            i = 0 if mine == 1 else 2
            r[i] += 1
            r[i + 1] += mine == truth
    return out


@pam_bp.route('/<lang_code>/pam/admin/verifier-weights')
@login_required
@role_required('admin')
def pam_verifier_weights_page(lang_code):
    g.lang_code = lang_code
    sel_user, sel_species = _int_arg('user'), _int_arg('species')
    engine = get_pam_engine()
    with engine.connect() as conn:
        ps.forget()
        threshold = ps.weighted_threshold(conn)
        k = ps.experience_k(conn)
        weighted_on = ps.weighted_mode(conn)
        setting = {'editable': ps.table_ready(conn), 'fields': {}}
        for key in (ps.THRESHOLD_KEY, ps.EXPERIENCE_K_KEY):
            _default, lo, hi = ps.SETTINGS[key]
            setting['fields'][key] = {'value': ps.value(conn, key), 'stored': ps.info(conn, key),
                                      'fallback': ps.fallback(key), 'min': lo, 'max': hi}
        pair_weight = threshold / 2
        missing = not vw.table_ready(conn)
        recs, updated_at, sides, species, waiting = [], None, {}, {}, 0
        if not missing:
            recs = vw.records(conn)
            updated_at = conn.execute(text(f'SELECT MAX(updated_at) FROM {vw.TABLE}')).scalar()
            sides = _side_records(conn)
            species = _species_names(conn)
            waiting = conn.execute(text("""
                SELECT COUNT(*) FROM segments s WHERE s.status = 'pending'
                  AND (SELECT COUNT(*) FROM segment_verifications sv
                       WHERE sv.segment_id = s.id AND sv.verification_result IN (0, 1)) >= 2
            """)).scalar() or 0
    common = dict(threshold=threshold, k=k, pair_weight=pair_weight, setting=setting,
                  running=vw.refresh_running(), weighted_on=weighted_on, waiting=waiting)
    if missing:
        return render_template('pam_verifier_weights.html', missing=True, rows=[], people=[],
                               users=[], species_opts=[], updated_at=None,
                               sel_user=None, sel_species=None, **common)

    names = _people({u for u, _s, _n, _c in recs} | set(sides))

    def person(uid):
        return names.get(uid, (f'#{uid}', ''))

    summary, rows = {}, []
    for uid, sid, n, conf in recs:
        w = verifier_weight(conf, n, k)
        s = summary.setdefault(uid, {'n': 0, 'confirmed': 0, 'species': 0, 'pair': 0})
        s['n'] += n
        s['confirmed'] += conf
        s['species'] += 1
        pair = w >= pair_weight - 1e-9
        s['pair'] += pair
        if (sel_user is None or uid == sel_user) and (sel_species is None or sid == sel_species):
            login, full = person(uid)
            rows.append({'user_id': uid, 'login': login, 'full_name': full,
                         'species_id': sid, 'species': species.get(sid, f'#{sid}'),
                         'n': n, 'confirmed': conf, 'precision': conf / n if n else None,
                         'weight': w, 'pair': pair})
    rows.sort(key=lambda r: (r['login'].lower(), -r['n']))

    def pct(a, b):
        return a / b if b else None

    people = []
    for uid, s in summary.items():
        login, full = person(uid)
        side = sides.get(uid, [0, 0, 0, 0])
        people.append({'user_id': uid, 'login': login, 'full_name': full,
                       'n': s['n'], 'confirmed': s['confirmed'],
                       'precision': pct(s['confirmed'], s['n']),
                       'n_yes': side[0], 'precision_yes': pct(side[1], side[0]),
                       'n_no': side[2], 'precision_no': pct(side[3], side[2]),
                       'species': s['species'], 'pair': s['pair']})
    people.sort(key=lambda p: -p['n'])

    species_opts = sorted({(sid, species.get(sid, f'#{sid}')) for _u, sid, _n, _c in recs},
                          key=lambda x: x[1].lower())
    users = sorted(((p['user_id'], p['login']) for p in people), key=lambda x: x[1].lower())
    if isinstance(updated_at, str):
        updated_at = datetime.fromisoformat(updated_at)
    return render_template('pam_verifier_weights.html', missing=False, rows=rows, people=people,
                           users=users, species_opts=species_opts, updated_at=updated_at,
                           sel_user=sel_user, sel_species=sel_species, **common)


def _back():
    return redirect(url_for('pam.pam_verifier_weights_page', lang_code=g.lang_code))


@pam_bp.route('/<lang_code>/pam/admin/verifier-weights/refresh', methods=['POST'])
@login_required
@role_required('admin')
def pam_verifier_weights_refresh(lang_code):
    g.lang_code = lang_code
    engine = get_pam_engine()
    with engine.connect() as conn:
        ready = vw.table_ready(conn)
    if not ready:
        flash(_('Таблиці ваг ще немає: запустіть scripts.init_pam_weighted_consensus --apply.'),
              'warning')
    elif vw.start_refresh(engine):
        flash(_('Перерахунок ваг запущено у фоні. Оновіть сторінку за хвилину.'), 'success')
    else:
        flash(_('Перерахунок ваг уже триває.'), 'info')
    return _back()


@pam_bp.route('/<lang_code>/pam/admin/verifier-weights/recheck', methods=['POST'])
@login_required
@role_required('admin')
def pam_verifier_weights_recheck(lang_code):
    """Apply the rule in force to pending segments with >= 2 yes/no votes."""
    g.lang_code = lang_code
    try:
        rechecked, closed = vw.recheck_pending(get_pam_engine())
        current_app.logger.info(f'[pam consensus] recheck by {current_user.username}: '
                                f'{rechecked} rechecked, {closed} closed')
        flash(_('Перевірено сегментів, що чекають: %(n)s; закрилося: %(closed)s.',
                n=rechecked, closed=closed), 'success')
    except Exception as exc:
        current_app.logger.error(f'pam consensus recheck failed: {exc}')
        flash(_('Не вдалося перевірити сегменти.'), 'danger')
    return _back()


@pam_bp.route('/<lang_code>/pam/admin/verifier-weights/settings', methods=['POST'])
@login_required
@role_required('admin')
def pam_verifier_weights_save_settings(lang_code):
    """Save the closing threshold and k (the page asks for confirmation first).
    Only values that changed are written."""
    g.lang_code = lang_code
    fields = ((ps.THRESHOLD_KEY, 'threshold', _('Поріг закриття')),
              (ps.EXPERIENCE_K_KEY, 'k', _('Поправка на досвід k')))
    new = {}
    for key, form_name, label in fields:
        if request.form.get(form_name) in (None, ''):
            continue
        parsed = ps.parse(key, request.form.get(form_name))
        if parsed is None:
            _d, lo, hi = ps.SETTINGS[key]
            flash(_('%(name)s має бути числом від %(lo)s до %(hi)s.', name=label, lo=lo, hi=hi),
                  'danger')
            return _back()
        new[key] = (parsed, label)
    try:
        with get_pam_engine().begin() as conn:
            if not ps.table_ready(conn):
                flash(_('Таблиці налаштувань ще немає: запустіть '
                        'scripts.init_pam_weighted_consensus --apply.'), 'warning')
                return _back()
            changes = []
            for key, (val, label) in new.items():
                ps.forget()
                old = ps.value(conn, key)
                if abs(old - val) < 1e-9:
                    continue
                ps.put(conn, key, val, current_user.username)
                changes.append(f'{label}: {old} → {val}')
                current_app.logger.info(
                    f'[pam_settings] {key}: {old} -> {val} by {current_user.username}')
        if changes:
            flash(_('Збережено: %(changes)s. Діє для нових голосів; щоб застосувати до '
                    'сегментів, що вже чекають, натисніть «Перевірити сегменти, що чекають».',
                    changes='; '.join(changes)), 'success')
        else:
            flash(_('Нічого не змінилось.'), 'info')
    except Exception as exc:
        current_app.logger.error(f'saving pam settings failed: {exc}')
        flash(_('Не вдалося зберегти налаштування.'), 'danger')
    return _back()


@pam_bp.route('/<lang_code>/pam/admin/verifier-weights/estimate')
@login_required
@role_required('admin')
def pam_verifier_weights_estimate(lang_code):
    """What a new threshold and k would change, read-only (JSON)."""
    g.lang_code = lang_code
    with get_pam_engine().connect() as conn:
        ps.forget()
        old, old_k = ps.weighted_threshold(conn), ps.experience_k(conn)
        new = ps.parse(ps.THRESHOLD_KEY, request.args.get('threshold', old))
        new_k = ps.parse(ps.EXPERIENCE_K_KEY, request.args.get('k', old_k))
        if new is None or new_k is None:
            return jsonify(error=_('Значення поза допустимими межами.')), 400
        recs = vw.records(conn)
        species = _species_names(conn)
        pending = {seg: sv for seg, sv in vw.segment_votes(conn, "s.status = 'pending'").items()
                   if len(sv[1]) >= 2}

    w_old = {(u, s): verifier_weight(c, n, old_k) for u, s, n, c in recs}
    w_new = {(u, s): verifier_weight(c, n, new_k) for u, s, n, c in recs}
    pair_old, pair_new = old / 2, new / 2
    names = _people({u for u, _s in w_new})
    gained, lost = [], []
    for key, w in w_new.items():
        u, s = key
        was, now = w_old[key] >= pair_old - 1e-9, w >= pair_new - 1e-9
        if was != now:
            item = {'login': names.get(u, (f'#{u}', ''))[0], 'species': species.get(s, f'#{s}'),
                    'weight': round(w, 3)}
            (gained if now else lost).append(item)
    for lst in (gained, lost):
        lst.sort(key=lambda r: (r['login'].lower(), r['species'].lower()))

    def closes(threshold, weights):
        """{species_id: [yes, no]} pending segments it would close now.
        Without any weights the trigger applies the majority rule."""
        out = {}
        for sp, votes in pending.values():
            weight_of = (lambda u, sp=sp: weights.get((u, sp), 0.0)) if weights else None
            side = closing_decision(votes, weight_of, threshold)
            if side is not None:
                out.setdefault(sp, [0, 0])[0 if side == 1 else 1] += 1
        return out

    now_old, now_new = closes(old, w_old), closes(new, w_new)
    by_species = sorted(({'species': species.get(sp, f'#{sp}'), 'yes': c[0], 'no': c[1],
                          'count': c[0] + c[1]} for sp, c in now_new.items()),
                        key=lambda r: -r['count'])
    return jsonify(old=old, new=new, old_k=old_k, new_k=new_k,
                   pair_old=round(pair_old, 3), pair_new=round(pair_new, 3),
                   gained=gained, lost=lost, pending_total=len(pending),
                   close_now_old=sum(sum(c) for c in now_old.values()),
                   close_now_new=sum(sum(c) for c in now_new.values()),
                   close_now_species=by_species)
