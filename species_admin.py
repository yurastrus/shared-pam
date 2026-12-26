# SPDX-License-Identifier: AGPL-3.0-only
"""
Admin editor for the PAM species table (/<lang>/pam/admin/species).

Every column of `species` except the id and created_at is editable. Free text
only where values are unique per species (Latin and common names); taxonomy
and establishment means are dropdowns of the values already in the table plus
"add new". The Red Book category and required_role are fixed lists: the 2021
order defines the first, the roles table the second (a role nobody holds
would hide the species from everyone but admins).

Plain SQL over a whitelisted column list keeps it testable on SQLite. The CT
module has its own copy (submodules are independent, copies may diverge).
"""
from datetime import date

from flask import render_template, request, redirect, url_for, flash, g, abort
from flask_login import login_required
from sqlalchemy import text

from app.utils.decorators import role_required
from . import pam_bp
from .domain import _, _l
from .redbook import REDBOOK_CODES, REDBOOK_LABELS
from .utils import get_pam_engine

NEW_OPTION = '__new__'

# Taxonomic ranks from the top; picking a lower one fills the ones above it.
TAXON_RANKS = ('kingdom', 'phylum', 'class', 'order_rank', 'family', 'genus')

# (column, label, kind, max length, required). kind: text | choice | redbook | role | number
FIELDS = (
    ('scientific_name', _l('Латинська назва'), 'text', 255, True),
    ('common_name_uk', _l('Українська назва'), 'text', 255, False),
    ('common_name_en', _l('Англійська назва'), 'text', 255, False),
    ('kingdom', _l('Царство'), 'choice', 255, False),
    ('phylum', _l('Тип'), 'choice', 255, False),
    ('class', _l('Клас'), 'choice', 255, False),
    ('order_rank', _l('Ряд'), 'choice', 255, False),
    ('family', _l('Родина'), 'choice', 255, False),
    ('genus', _l('Рід'), 'choice', 255, False),
    ('establishment_means', _l('Статус присутності'), 'choice', 100, False),
    ('redbook2021', _l('Червона книга України (2021)'), 'redbook', 30, False),
    ('required_role', _l('Видимість (потрібна роль)'), 'role', 50, False),
    ('audio_min_confidence', _l('Обробка аудіо: мінімальна впевненість (0–1)'), 'number', None, False),
    ('audio_season_from', _l('Обробка аудіо: сезон від (ММ-ДД)'), 'season', None, False),
    ('audio_season_to', _l('Обробка аудіо: сезон до (ММ-ДД)'), 'season', None, False),
    ('audio_verify_percent', _l('Обробка аудіо: частка на верифікацію, % (порожньо = автоматично)'), 'number', None, False),
)
COLUMNS = tuple(f[0] for f in FIELDS)
# column -> (default, min, max, decimals); same as migrations 0019 and 0023 (None = automatic, segment_rates).
NUMBERS = {'audio_min_confidence': (0.9, 0, 1, 3), 'audio_verify_percent': (None, 0, 100, 2)}
SEASON_DEFAULTS = {'audio_season_from': '01-01', 'audio_season_to': '12-31'}      # migration 0022
CHOICE_COLUMNS = tuple(f[0] for f in FIELDS if f[2] == 'choice')


def _q(col):
    return '"class"' if col == 'class' else col


def list_species(conn):
    cols = ', '.join(_q(c) for c in COLUMNS)
    rows = conn.execute(text(f'SELECT species_id AS id, {cols} FROM species ORDER BY scientific_name'))
    return [dict(r._mapping) for r in rows]


def get_species(conn, species_id):
    cols = ', '.join(_q(c) for c in COLUMNS)
    row = conn.execute(text(f'SELECT species_id AS id, {cols} FROM species WHERE species_id = :i'),
                       {'i': species_id}).first()
    return dict(row._mapping) if row else None


def role_names():
    from app.models import Role
    return [r.name for r in Role.query.order_by(Role.name).all()]


def choice_values(rows):
    """Distinct non-empty values per dropdown column, sorted."""
    return {c: sorted({r[c] for r in rows if r.get(c)}) for c in CHOICE_COLUMNS}


def taxonomy_parents(rows):
    """{rank: {value: {higher_rank: value}}} from the first species that has them.

    Lets the form fill family/order/class... once a genus is picked.
    """
    out = {rank: {} for rank in TAXON_RANKS}
    for r in rows:
        for i, rank in enumerate(TAXON_RANKS):
            val = r.get(rank)
            if not val:
                continue
            parents = out[rank].setdefault(val, {})
            for higher in TAXON_RANKS[:i]:
                if r.get(higher) and higher not in parents:
                    parents[higher] = r[higher]
    return out


def _parse_number(col, label, raw, errors):
    """Number within the column's range; an empty field means the default."""
    default, lo, hi, decimals = NUMBERS[col]
    if not raw.strip():
        return default
    try:
        val = round(float(raw.replace(',', '.')), decimals)
    except ValueError:
        val = None
    if val is None or not lo <= val <= hi:
        errors.append(_('«%(f)s» має бути числом від %(lo)s до %(hi)s.', f=label, lo=lo, hi=hi))
        return default
    return val


def _parse_season(col, label, raw, errors):
    """'MM-DD' ('2-5' is accepted too); an empty field means the whole year."""
    raw = raw.strip()
    if not raw:
        return SEASON_DEFAULTS[col]
    try:
        month, day = raw.replace('.', '-').split('-')
        return date(2000, int(month), int(day)).strftime('%m-%d')      # a leap year: 02-29 is a day
    except ValueError:
        errors.append(_('«%(f)s» має бути датою у вигляді ММ-ДД, наприклад 02-15.', f=label))
        return SEASON_DEFAULTS[col]


def parse_form(form, roles):
    """Form -> (values, errors). Pure; uniqueness is checked by save_species."""
    values, errors = {}, []
    for col, label, kind, max_len, required in FIELDS:
        raw = form.get(col, '')
        if kind == 'number':
            values[col] = _parse_number(col, label, raw, errors)
            continue
        if kind == 'season':
            values[col] = _parse_season(col, label, raw, errors)
            continue
        if kind == 'choice' and raw == NEW_OPTION:
            raw = form.get(f'{col}__new', '')
        val = ' '.join(raw.split()) or None
        if kind == 'redbook' and val is not None and val not in REDBOOK_CODES:
            errors.append(_('Невідома категорія Червоної книги: %(v)s', v=val))
            val = None
        if kind == 'role' and val is not None and val not in roles:
            errors.append(_('Невідома роль: %(v)s', v=val))
            val = None
        if required and not val:
            errors.append(_('Поле «%(f)s» обов\'язкове.', f=label))
        elif val and max_len and len(val) > max_len:
            errors.append(_('Поле «%(f)s» довше за %(n)s символів.', f=label, n=max_len))
        values[col] = val
    return values, errors


def save_species(conn, species_id, values):
    """Insert (species_id None) or update. Returns (id, errors)."""
    dup = conn.execute(
        text('SELECT species_id FROM species WHERE lower(scientific_name) = lower(:n) '
             'AND species_id <> :i'),
        {'n': values['scientific_name'], 'i': species_id or -1}).first()
    if dup:
        return None, [_('Вид з такою латинською назвою вже є.')]
    if species_id is not None:
        if get_species(conn, species_id) is None:
            return None, [_('Вид не знайдено.')]
        sets = ', '.join(f'{_q(c)} = :{c}' for c in COLUMNS)
        conn.execute(text(f'UPDATE species SET {sets} WHERE species_id = :id'),
                     dict(values, id=species_id))
        return species_id, []
    cols = ', '.join(_q(c) for c in COLUMNS)
    params = ', '.join(f':{c}' for c in COLUMNS)
    new_id = conn.execute(
        text(f'INSERT INTO species ({cols}) VALUES ({params}) RETURNING species_id'),
        values).scalar()
    return new_id, []


def _form_context(conn, species, errors=()):
    rows = list_species(conn)
    return dict(species=species, fields=FIELDS, choices=choice_values(rows),
                taxonomy=taxonomy_parents(rows), redbook_codes=REDBOOK_CODES,
                redbook_labels=REDBOOK_LABELS, roles=role_names(),
                numbers=NUMBERS, new_option=NEW_OPTION, errors=list(errors))


@pam_bp.route('/<lang_code>/pam/admin/species')
@login_required
@role_required('admin')
def species_admin_list(lang_code):
    with get_pam_engine().connect() as conn:
        rows = list_species(conn)
    return render_template('pam_species_admin_list.html', rows=rows,
                           redbook_labels=REDBOOK_LABELS,
                           redbook_rank={c: f'{i:02d}' for i, c in enumerate(REDBOOK_CODES)})


@pam_bp.route('/<lang_code>/pam/admin/species/new', methods=['GET', 'POST'])
@pam_bp.route('/<lang_code>/pam/admin/species/<int:species_id>', methods=['GET', 'POST'])
@login_required
@role_required('admin')
def species_admin_edit(lang_code, species_id=None):
    engine = get_pam_engine()
    if request.method == 'POST':
        values, errors = parse_form(request.form, role_names())
        if not errors:
            with engine.begin() as conn:
                saved_id, errors = save_species(conn, species_id, values)
            if not errors:
                flash(_('Збережено: %(n)s', n=values['scientific_name']), 'success')
                return redirect(url_for('pam.species_admin_list',
                                        lang_code=g.lang_code) + f'#sp-{saved_id}')
        with engine.connect() as conn:
            ctx = _form_context(conn, dict(values, id=species_id), errors)
        return render_template('pam_species_admin_edit.html', **ctx), 400

    with engine.connect() as conn:
        if species_id is None:
            species = {c: None for c in COLUMNS}
            species['id'] = None
        else:
            species = get_species(conn, species_id)
            if species is None:
                abort(404)
        ctx = _form_context(conn, species)
    return render_template('pam_species_admin_edit.html', **ctx)
