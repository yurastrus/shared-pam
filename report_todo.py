# SPDX-License-Identifier: AGPL-3.0-only
"""«Що доробити»: what would improve the PAM report most, written next to it.

A working list for the institution, not part of the report: which recordings to
listen to, which recorders fell silent, what else keeps numbers out. Three
levels of importance instead of a score, because the order is a rule, not a
measurement:

1. what adds or removes a statement about a Red Data Book species, or leaves a
   whole class of animals out of the report;
2. what a printed number or date depends on;
3. what makes the list of species safer.

``fetch_clips`` and ``fetch_visits`` read pam_db, the rest is pure.
"""
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import text

from . import gap_analysis as ga
from . import report_kit as rk
from . import report_metrics as rm
from . import report_thresholds as rt
from .service_forecast import PURPOSE_INSTALL, PURPOSE_REMOVED, PURPOSE_ROUTINE

CLIPS_PER_SPECIES = 3
MAX_REDBOOK = 40
MAX_FREQUENT = 15
SILENT_DAYS = 14          # no recordings this long before the next visit
UNREAD_DAYS = 60          # and this long without any visit after the last recording
EARLY_DAYS = 7            # recordings to check around a doubtful arrival

T = {
    'uk': {
        'title': 'Що доробити до звіту акустичного моніторингу',
        'intro': 'Робочий список, до звіту не входить. Пункти йдуть від найважливіших. Після прослуховування чи довантаження записів сформуйте звіт знову.',
        'how': 'Прослухати фрагменти можна на сторінці «Верифікація» модуля PAM. Стовпчик «На сайті» показує, чи є вже фрагмент у черзі; якщо ні, його треба нарізати з архіву записів на сторінці «Підбір і завантаження фрагментів».',
        'level': {1: 'Спершу', 2: 'Далі', 3: 'За нагоди'},
        'nothing': 'Доробляти нічого: за правилами цього списку зауважень немає.',
        'h_classifier': 'Записи не опрацьовано класифікатором земноводних',
        'classifier': 'FrogNET до записів цього періоду не застосовували ({days} реєстраторо-діб з лютого до серпня). Поки цього не зроблено, у звіті немає земноводних.',
        'h_redbook': 'Види Червоної книги без жодного підтвердження',
        'redbook': 'Класифікатор назвав {n} видів Червоної книги України, яких ніхто не підтвердив, тому у звіті їх немає. Одного підтвердженого фрагмента досить, щоб вид потрапив у звіт (якщо він має потрібний мінімум детекцій). Першими стоять види з найбільшою кількістю детекційних діб; види, автоматичні визначення яких зазвичай хибні, стоять у кінці з позначкою ‡.',
        'redbook_cols': ['Вид', 'Детекц. діб', 'Локацій', 'Перевірено на платформі (з них підтверджено)'],
        'h_clips_redbook': 'Фрагменти видів Червоної книги з найвищим балом',
        'h_arrivals': 'Сумнівні дати прильоту',
        'arrivals': 'Ці дати стоять у звіті зі знаком питання. Прослухайте перші записи: якщо вид підтвердиться, знак зникне, якщо ні, дата зміниться.',
        'h_silent': 'Реєстратори, що замовкли',
        'silent': 'Записи обриваються щонайменше за {days} діб до наступного візиту або їх немає понад {unread} діб без візиту. Перевірте, чи всі записи з картки завантажено; якщо всі, прилад зупинився раніше (батареї, картка, несправність), і за ці доби даних не буде.',
        'silent_cols': ['Локація', 'Останній запис', 'Наступний візит', 'Діб без записів', 'Що зробити'],
        'visit': {PURPOSE_ROUTINE: 'обслуговування', PURPOSE_INSTALL: 'встановлення', PURPOSE_REMOVED: 'демонтаж'},
        'no_visit': 'не було',
        'do_check': 'перевірити повноту завантаження', 'do_visit': 'зняти дані, оглянути прилад',
        'h_frequent': 'Найчастіші види без підтверджень',
        'frequent': 'Види з найбільшою кількістю детекційних діб, жодної детекції яких за період не підтверджено. По одному-два фрагменти на вид зроблять видовий список надійним.',
        'h_new': 'Уперше виявлені цього року і не підтверджені',
        'new': 'Звіт називає ці види новими порівняно з минулими роками. Без прослуховування це може бути помилка класифікатора.',
        'h_short': 'Локації, що не входять у частку локацій',
        'short': 'Менше ніж {days} діб записів за період: {names}. Якщо з них є незавантажені записи, довантажте.',
        'h_coords': 'Локації без точних координат',
        'coords': 'На карти і у відстані не потрапляють: {names}. Уточніть координати.',
        'clip_cols': ['Вид', 'Локація', 'Дата і час', 'Бал', 'На сайті'],
        'clip_file': 'Файл, секунда',
        'yes': 'так', 'no': 'ні',
        'table_word': 'Таблиця', 'figure_word': 'Рис.',
    },
    'en': {
        'title': 'To do for the acoustic monitoring report',
        'intro': 'A working list, not part of the report. The most important items come first. After listening or uploading, build the report again.',
        'how': 'Clips are checked on the Verification page of the PAM module. The column "On the site" shows whether the clip is already in the queue; if not, cut it from the recording archive on the sample upload page.',
        'level': {1: 'First', 2: 'Next', 3: 'When possible'},
        'nothing': 'Nothing to do: this list has no remarks.',
        'h_classifier': 'Recordings not processed by the amphibian classifier',
        'classifier': 'FrogNET was not run on the recordings of this period ({days} recorder-days from February to August). Until it is, the report has no amphibians.',
        'h_redbook': 'Red Data Book species without any confirmation',
        'redbook': 'The classifier named {n} Red Data Book of Ukraine species that nobody has confirmed, so the report leaves them out. One confirmed clip is enough for a species to enter the report (if it has the minimum number of detections). Species with the most detection days come first; those whose automatic identifications are usually wrong are at the end, marked ‡.',
        'redbook_cols': ['Species', 'Det. days', 'Locations', 'Checked on the platform (of them confirmed)'],
        'h_clips_redbook': 'Highest-scored clips of Red Data Book species',
        'h_arrivals': 'Doubtful arrival dates',
        'arrivals': 'These dates carry a question mark in the report. Listen to the first recordings: if the species is confirmed the mark goes away, if not the date changes.',
        'h_silent': 'Recorders that fell silent',
        'silent': 'Recordings stop at least {days} days before the next visit, or there have been none for over {unread} days without a visit. Check that everything on the card was uploaded; if so, the recorder stopped early (batteries, card, fault) and there will be no data for these days.',
        'silent_cols': ['Location', 'Last recording', 'Next visit', 'Days without recordings', 'What to do'],
        'visit': {PURPOSE_ROUTINE: 'service', PURPOSE_INSTALL: 'installation', PURPOSE_REMOVED: 'removal'},
        'no_visit': 'none',
        'do_check': 'check that the upload is complete', 'do_visit': 'collect data, inspect the recorder',
        'h_frequent': 'Most frequent species without confirmation',
        'frequent': 'Species with the most detection days and no confirmed detection in the period. One or two clips each make the species list reliable.',
        'h_new': 'New this year and not confirmed',
        'new': 'The report calls these species new compared with earlier years. Without listening this may be a classifier error.',
        'h_short': 'Locations left out of the share of locations',
        'short': 'Fewer than {days} days of recordings in the period: {names}. If some of their recordings were not uploaded, upload them.',
        'h_coords': 'Locations without exact coordinates',
        'coords': 'Left out of maps and distances: {names}. Correct the coordinates.',
        'clip_cols': ['Species', 'Location', 'Date and time', 'Score', 'On the site'],
        'clip_file': 'File, second',
        'yes': 'yes', 'no': 'no',
        'table_word': 'Table', 'figure_word': 'Fig.',
    },
}


# ─── Reading pam_db ───────────────────────────────────────────────────────────

def fetch_clips(conn, wanted, inst_condition, inst_params, per_species=CLIPS_PER_SPECIES):
    """Best unchecked detections: {species id: [clip]}, one per location and day.

    Nothing below ``report_thresholds.OWN_MIN``: such a clip is a waste of a listener.

    ``wanted``: {species id: (first day, last day)}.
    """
    if not wanted:
        return {}
    ids = sorted(wanted)
    rows = conn.execute(text(f"""
        WITH w AS (SELECT * FROM unnest(CAST(:c_ids AS int[]), CAST(:c_from AS date[]),
                                        CAST(:c_to AS date[])) AS u(species_id, d0, d1)),
        best AS (
            SELECT DISTINCT ON (d.species_id, r.location_id, (r.datetime_start AT TIME ZONE :tz)::date)
                   d.species_id, d.detection_id, d.confidence, d.start_s, r.filename, l.location_name,
                   (r.datetime_start + COALESCE(d.start_s, 0) * INTERVAL '1 second') AT TIME ZONE :tz AS at
            FROM detections d
            JOIN w ON w.species_id = d.species_id
            JOIN recordings r ON r.recording_id = d.recording_id
            JOIN locations l ON l.location_id = r.location_id
            LEFT JOIN detection_verification_map dvm ON dvm.detection_id = d.detection_id
            WHERE dvm.verification_result IS NULL AND d.confidence >= :c_min
              AND (r.datetime_start AT TIME ZONE :tz)::date BETWEEN w.d0 AND w.d1
              AND {inst_condition}
            ORDER BY d.species_id, r.location_id, (r.datetime_start AT TIME ZONE :tz)::date, d.confidence DESC
        ),
        ranked AS (SELECT best.*, ROW_NUMBER() OVER (PARTITION BY species_id
                                                     ORDER BY confidence DESC, detection_id) AS rn FROM best)
        SELECT species_id, location_name, at, confidence, filename, start_s,
               EXISTS (SELECT 1 FROM segments sg WHERE sg.detection_id = ranked.detection_id
                                                   AND sg.status = 'pending') AS on_site
        FROM ranked WHERE rn <= :c_n ORDER BY species_id, rn
    """), dict(inst_params, tz=ga.LOCAL_TZ, c_ids=ids, c_from=[wanted[i][0] for i in ids],
               c_to=[wanted[i][1] for i in ids], c_n=per_species, c_min=rt.OWN_MIN)).fetchall()
    out = defaultdict(list)
    for sid, place, at, score, filename, start_s, on_site in rows:
        out[int(sid)].append({'location': place, 'at': at, 'score': float(score), 'file': filename,
                              'second': float(start_s or 0), 'on_site': bool(on_site)})
    return dict(out)


def fetch_visits(conn, inst_condition, inst_params):
    """{location id: [(local day, purpose)]}, oldest first, "other" visits left out."""
    out = defaultdict(list)
    for lid, day, purpose in conn.execute(text(f"""
        SELECT sv.location_id, (sv.visit_datetime AT TIME ZONE :tz)::date, sv.visit_purpose_id
        FROM service_visits sv JOIN locations l ON l.location_id = sv.location_id
        WHERE sv.visit_purpose_id = ANY(:purposes) AND {inst_condition}
        ORDER BY sv.visit_datetime, sv.id
    """), dict(inst_params, tz=ga.LOCAL_TZ,
               purposes=[PURPOSE_ROUTINE, PURPOSE_INSTALL, PURPOSE_REMOVED])).fetchall():
        out[lid].append((day, purpose))
    return dict(out)


# ─── Rules ────────────────────────────────────────────────────────────────────

def silent_recorders(locations, visits, today):
    """Rows for recorders whose recordings stopped early, longest silence first.

    Data arrive with a visit, so silence is measured to the first visit after the
    last recording. Without such a visit the card may still be in the recorder:
    then only a long wait counts.
    """
    out = []
    for r in locations:
        after = next(((d, p) for d, p in visits.get(r['id'], ()) if d > r['last']), None)
        days = ((after[0] if after else today) - r['last']).days
        if days >= (SILENT_DAYS if after else UNREAD_DAYS):
            out.append({'name': r['name'], 'last': r['last'], 'visit': after, 'days': days})
    return sorted(out, key=lambda r: (-r['days'], r['name'] or ''))


def plan(report, start, end):
    """What the report leaves open: species lists for each item, from its own numbers."""
    checked = report.get('checked') or {}
    unconfirmed = sorted((dict(r, unreliable=rt.unreliable(checked.get(r['id'])))
                          for r in report.get('unconfirmed', ())),
                         key=lambda r: (r['unreliable'], -r['days'], r['latin']))
    redbook = [r for r in unconfirmed if r['redbook']][:MAX_REDBOOK]
    phen = report.get('phenology') or {'arrivals': {}, 'years': [], 'species': []}
    last = len(phen['years']) - 1
    by_id = {r['id']: r for r in phen['species']}
    arrivals = [(by_id[sid], dated[last]) for sid, dated in phen['arrivals'].items()
                if dated.get(last) and dated[last]['doubtful']]
    arrivals.sort(key=lambda a: (not a[0].get('redbook'), a[1]['start']))
    compare = report.get('compare')
    new_ids = {r['id'] for r in (compare['new'] if compare else ())}
    new = [r for r in unconfirmed if r['id'] in new_ids and not r['redbook']]
    frequent = [r for r in unconfirmed if r['id'] not in new_ids and not r['redbook']][:MAX_FREQUENT]
    wanted = {r['id']: (start, end) for r in redbook + new + frequent}
    # An arrival is settled by the days around it, whatever else the species needs.
    early = {r['id']: (e['start'], e['start'] + timedelta(EARLY_DAYS)) for r, e in arrivals}
    return {'redbook': redbook, 'arrivals': arrivals, 'new': new, 'frequent': frequent,
            'wanted': wanted, 'early': early}


def spring_days(report):
    """Recorder-days from February to August, when amphibians call."""
    return sum(n for (_y, m), n in report['effort_month'].items() if 2 <= m <= 8)


def collect(conn, report, inst_condition, inst_params, start, end, today=None):
    """Everything the file prints."""
    todo = plan(report, start, end)
    todo['clips'] = fetch_clips(conn, todo['wanted'], inst_condition, inst_params)
    todo['early_clips'] = fetch_clips(conn, todo['early'], inst_condition, inst_params)
    todo['silent'] = silent_recorders(report['locations'], fetch_visits(conn, inst_condition, inst_params),
                                      today or date.today())
    days = spring_days(report)
    todo['no_frognet'] = days if days and report.get('classifiers') and not any(
        c.startswith('FrogNET') for c in report['classifiers']) else 0
    todo['short'] = [r['name'] for r in report['locations'] if r['recorder_days'] < rm.MIN_EFFORT_DAYS]
    todo['imprecise'] = [r['name'] for r in report['locations'] if not r['precise']]
    todo['checked'] = report.get('checked') or {}
    todo['exact'] = report.get('exact_coords', True)
    return todo


# ─── File ─────────────────────────────────────────────────────────────────────

def write_docx(todo, path, *, lang, institution_name, start, end):
    lang = 'en' if lang == 'en' else 'uk'
    t = T[lang]
    w = rk.DocxWriter(table_word=t['table_word'], figure_word=t['figure_word'])
    w.title(t['title'], [institution_name, f"{start.strftime('%d.%m.%Y')} – {end.strftime('%d.%m.%Y')}"])
    w.para(t['intro'])
    w.para(t['how'])

    def name(r):
        return (r['name_en'] if lang == 'en' else r['name_uk']) + ('‡' if r.get('unreliable') else '')

    def score(value):
        # Never round 0.999 up to a 1.00 the classifier did not give.
        out = f'{int(value * 1000) / 1000:.3f}'
        return out if lang == 'en' else out.replace('.', ',')

    def clips(caption, species, found):
        rows = [(name(r), c['location'], c['at'].strftime('%d.%m.%Y %H:%M:%S'), score(c['score']),
                 t['yes'] if c['on_site'] else t['no'],
                 # File names may hold the coordinates of the recorder (coord_privacy.py).
                 *([f"{c['file']}, {c['second']:.0f}"] if todo['exact'] else []))
                for r in species for c in found.get(r['id'], ())]
        if rows:
            w.table(caption, t['clip_cols'] + ([t['clip_file']] if todo['exact'] else []), rows,
                    col_widths_cm=[3.2, 4.0, 2.9, 1.4, 1.5, 4.0] if todo['exact'] else [4.2, 5.8, 3.4, 1.6, 2.0],
                    font_size=9)

    items = []          # (level, heading, writer)
    if todo['no_frognet']:
        items.append((1, t['h_classifier'], lambda: w.para(t['classifier'].format(days=todo['no_frognet']))))
    if todo['redbook']:
        def redbook():
            w.para(t['redbook'].format(n=len(todo['redbook'])))
            w.table(t['h_redbook'], t['redbook_cols'], [
                (name(r), r['days'], r['n_locations'], '{1} ({0})'.format(*todo['checked'].get(r['id'], (0, 0))))
                for r in todo['redbook']], col_widths_cm=[6.0, 3.0, 3.0, 5.0], font_size=10, center_cols=(1, 2, 3))
            clips(t['h_clips_redbook'], todo['redbook'], todo['clips'])
        items.append((1, t['h_redbook'], redbook))
    if todo['arrivals']:
        def arrivals():
            w.para(t['arrivals'])
            clips(t['h_arrivals'], [r for r, _e in todo['arrivals']], todo['early_clips'])
        items.append((2, t['h_arrivals'], arrivals))
    if todo['silent']:
        def silent():
            w.para(t['silent'].format(days=SILENT_DAYS, unread=UNREAD_DAYS))
            w.table(t['h_silent'], t['silent_cols'], [
                (r['name'], r['last'].strftime('%d.%m.%Y'),
                 f"{r['visit'][0].strftime('%d.%m.%Y')}, {t['visit'][r['visit'][1]]}" if r['visit'] else t['no_visit'],
                 r['days'], t['do_check'] if r['visit'] else t['do_visit']) for r in todo['silent']],
                col_widths_cm=[5.2, 2.5, 3.5, 2.0, 3.8], font_size=10)
        items.append((2, t['h_silent'], silent))
    if todo['new']:
        items.append((2, t['h_new'], lambda: (w.para(t['new']), clips(t['h_new'], todo['new'], todo['clips']))))
    if todo['short']:
        items.append((2, t['h_short'], lambda: w.para(t['short'].format(
            days=rm.MIN_EFFORT_DAYS, names='; '.join(todo['short'])))))
    if todo['frequent']:
        items.append((3, t['h_frequent'], lambda: (
            w.para(t['frequent']), clips(t['h_frequent'], todo['frequent'], todo['clips']))))
    if todo['imprecise']:
        items.append((3, t['h_coords'], lambda: w.para(t['coords'].format(names='; '.join(todo['imprecise'])))))
    if not items:
        w.para(t['nothing'])
    level = None
    for rank, heading, write in items:
        if rank != level:
            w.heading(t['level'][rank])
            level = rank
        w.heading(heading, level=2)
        write()
    w.save(path)
    return path
