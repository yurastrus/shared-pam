# SPDX-License-Identifier: AGPL-3.0-only
"""Admin page: every coefficient of the automatic choice of verification segments.

``/<lang>/pam/admin/segment-selection``. The rule is in segment_rates.py, the values in
pam_settings (names in SEGMENT_RATES). Like the closing rule on the verifier weights page:
"Estimate" shows the thresholds of one location with the new values before anything is saved;
saved values apply from the next portion of files (the worker reads them within half a minute).
"""
from datetime import datetime

from flask import current_app, flash, g, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import text

from app.utils.decorators import role_required

from . import pam_bp
from . import pam_settings as ps
from . import segment_rates as sr
from .domain import _
from .utils import get_pam_engine


def _fields():
    """[(name, label, hint, step)] in the order of the page."""
    return [
        ('rare_factor', _('Коефіцієнт для видів Червоної книги'),
         _('У скільки разів більше фрагментів отримує вид із Червоної книги, ніж звичайний.'), '1'),
        ('enough', _('Скільки фрагментів виду досить'),
         _('Коли в околиці вже стільки фрагментів виду (перевірених або нарізаних), його частка стає найменшою.'), '5'),
        ('min_need', _('Найменша частка відомого виду'),
         _('Скільки від повної частки отримує вид, якого вже досить. 0,2 означає п’яту частину.'), '0.05'),
        ('radius_km', _('Радіус околиці, км'),
         _('За точками в цьому радіусі рахується, як часто вид тут трапляється і скільки його вже перевірено.'), '5'),
        ('prior_hours', _('Вага загальної бази, годин'),
         _('Скільки годин запису «важить» середнє по всій базі. Мало записів поруч означає, що діє переважно воно.'), '50'),
        ('budget_per_vote', _('Нових фрагментів на один голос'),
         _('Бюджет = голоси за період × це число. Фрагмент закривають щонайменше двоє, тому 0,5.'), '0.05'),
        ('budget_min', _('Найменший бюджет за період'),
         _('Стільки фрагментів ріжеться, навіть коли ніхто не верифікує.'), '50'),
        ('budget_max', _('Найбільший бюджет за період'), _('Верхня межа бюджету.'), '100'),
        ('window_days', _('Період, діб'),
         _('За скільки останніх діб рахуються голоси, завантажене аудіо й нарізані фрагменти.'), '1'),
        ('min_hours', _('Найменший обсяг аудіо за період, годин'),
         _('Якщо завантажено менше, пороги рахуються, ніби стільки: кілька годин запису не заберуть увесь бюджет.'), '50'),
        ('cap_shares', _('Стеля на вид і локацію, часток'),
         _('Не більше стількох розрахункових часток виду з однієї локації за місяць запису.'), '1'),
    ]


def _back():
    return redirect(url_for('pam.pam_segment_selection_page', lang_code=g.lang_code))


def _parse(source, conn):
    """({name: value}, error message or None): the values sent, the ones in force for the rest."""
    rules = ps.segment_rates(conn)
    labels = {name: label for name, label, _hint, _step in _fields()}
    for name in rules:
        raw = source.get(name)
        if raw in (None, ''):
            continue
        rules[name] = ps.parse(ps.SEGMENT_RATE_PREFIX + name, raw)
        if rules[name] is None:
            _d, lo, hi = ps.SEGMENT_RATES[name]
            return None, _('%(name)s має бути числом від %(lo)s до %(hi)s.',
                           name=labels[name], lo=f'{lo:g}', hi=f'{hi:g}')
    if rules['budget_min'] > rules['budget_max']:
        return None, _('Найменший бюджет не може бути більшим за найбільший.')
    return rules, None


def _ready(conn):
    return conn.execute(text("SELECT count(*) FROM information_schema.columns WHERE table_name = 'segments' "
                             "AND column_name = 'selection_probability'")).scalar() > 0


@pam_bp.route('/<lang_code>/pam/admin/segment-selection')
@login_required
@role_required('admin')
def pam_segment_selection_page(lang_code):
    g.lang_code = lang_code
    with get_pam_engine().connect() as conn:
        if not (_ready(conn) and ps.table_ready(conn)):
            return render_template('pam_segment_selection.html', missing=True)
        ps.forget()
        rules = ps.segment_rates(conn)
        fields = [{'name': name, 'label': label, 'hint': hint, 'step': step, 'value': rules[name],
                   'fallback': ps.SEGMENT_RATES[name][0], 'min': ps.SEGMENT_RATES[name][1],
                   'max': ps.SEGMENT_RATES[name][2], 'stored': ps.info(conn, ps.SEGMENT_RATE_PREFIX + name)}
                  for name, label, hint, step in _fields()]
        now = sr.pace(conn, rules)
        locations = conn.execute(text(
            'SELECT location_id, location_name FROM locations ORDER BY location_name')).fetchall()
        last = conn.execute(text(
            'SELECT location_id, recorded_at FROM audio_uploads ORDER BY id DESC LIMIT 1')).first()
    return render_template('pam_segment_selection.html', missing=False, fields=fields, now=now, rules=rules,
                           locations=locations, last_location=last[0] if last else None,
                           month=(last[1] if last else datetime.now()).month)


@pam_bp.route('/<lang_code>/pam/admin/segment-selection/settings', methods=['POST'])
@login_required
@role_required('admin')
def pam_segment_selection_save(lang_code):
    """Only values that changed are written."""
    g.lang_code = lang_code
    with get_pam_engine().begin() as conn:
        if not ps.table_ready(conn):
            flash(_('Таблиці налаштувань ще немає: запустіть '
                    'scripts.init_pam_weighted_consensus --apply.'), 'warning')
            return _back()
        ps.forget()
        old = ps.segment_rates(conn)
        new, error = _parse(request.form, conn)
        if error:
            flash(error, 'danger')
            return _back()
        labels = {name: label for name, label, _hint, _step in _fields()}
        changes = []
        for name, val in new.items():
            if abs(old[name] - val) < 1e-9:
                continue
            ps.put(conn, ps.SEGMENT_RATE_PREFIX + name, val, current_user.username)
            changes.append(f'{labels[name]}: {old[name]:g} → {val:g}')
            current_app.logger.info(f'[pam_settings] auto_segment_{name}: {old[name]} -> {val} '
                                    f'by {current_user.username}')
    ps.forget()
    if changes:
        flash(_('Збережено: %(changes)s. Діє для наступних оброблених файлів; уже нарізані фрагменти не змінюються.',
                changes='; '.join(changes)), 'success')
    else:
        flash(_('Нічого не змінилось.'), 'info')
    return _back()


@pam_bp.route('/<lang_code>/pam/admin/segment-selection/estimate')
@login_required
@role_required('admin')
def pam_segment_selection_estimate(lang_code):
    """Thresholds of one location and month, in force and with the values sent (JSON, read-only)."""
    g.lang_code = lang_code
    location_id, month = request.args.get('location', type=int), request.args.get('month', type=int)
    if location_id is None or month not in range(1, 13):
        return jsonify(error=_('Оберіть локацію й місяць.')), 400
    with get_pam_engine().connect() as conn:
        ps.forget()
        rules, error = _parse(request.args, conn)
        if error:
            return jsonify(error=error), 400
        old, new = sr.place(conn, location_id, month), sr.place(conn, location_id, month, rules)
        lang = 'common_name_en' if g.lang_code == 'en' else 'common_name_uk'
        names = {r[0]: r[1] or r[2] for r in conn.execute(text(
            f'SELECT species_id, {lang}, scientific_name FROM species'))}
    rows = [{'species': names.get(s, f'#{s}'), 'rare': s in new['rare'], 'fixed': s in new['fixed'],
             'expected': round(n, 1), 'have': new['have'].get(s, 0),
             'p_old': old['probability'].get(s, 0), 'p_new': new['probability'].get(s, 0),
             'n_old': round(old['expected'].get(s, 0) * old['probability'].get(s, 0), 1),
             'n_new': round(n * new['probability'].get(s, 0), 1)}
            for s, n in new['expected'].items()]
    rows.sort(key=lambda r: (-r['n_new'], r['species']))
    keep = ('votes', 'budget', 'cut_recently', 'hours', 'brake', 'neighbours')
    return jsonify(old={k: old[k] for k in keep}, new={k: new[k] for k in keep}, rows=rows)
