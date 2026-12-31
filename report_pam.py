# SPDX-License-Identifier: AGPL-3.0-only
"""Acoustic (PAM) report for one institution and period, as a DOCX (Beta).

The acoustic twin of shared-ct ``report_ct.py``, built on this module's own
rules so the numbers agree with the gap-analysis page:

* data come from ``gap_analysis.fetch_gap_data`` + ``apply_threshold``: a
  record is a *detection day*, one species at one recorder on one local
  calendar day (Europe/Kyiv) with a classifier score at or above the chosen
  threshold; detections rejected by verification never count, confirmed ones
  always count;
* ``verified_only`` (the page default) keeps only detection days confirmed by
  verifiers: BirdNET gives many false positives, including species that
  cannot occur on the territory, and a reader of the report may not catch
  them;
* ``min_detections`` leaves out species with fewer detections (classifier
  segments passing the rules above) in the whole period, Red Data Book species
  included;
* Red Data Book species come first: own section before the species list, first
  among the maps, always in the seasonal and diel charts;
* effort is recorder-days (days with at least one recording) and recording
  hours;
* species visibility follows the user's role (``required_role``), as on every
  other PAM page.

Generic parts (boundaries, maps, DOCX, jobs) are in ``report_kit.py``.
"""
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date

from sqlalchemy import text

from . import coord_privacy
from . import gap_analysis as ga
from . import report_kit as rk

MAX_SPECIES_MAPS = 12
# Slider "at least N detections of a species in the period".
MIN_DETECTIONS_LOW, MIN_DETECTIONS_HIGH, MIN_DETECTIONS_DEFAULT = 1, 100, 5
# Fewer verified detection days than this: the page warns that the verified
# report will be thin and offers to build from all detections instead.
VERIFIED_FEW_DAYS = 20
TOP_CHART_SPECIES = 20
SEASON_SPECIES = 6      # per chart; more Red Data Book species = more charts
DIEL_SPECIES = 6
MAP_WIDTH_IN = 6.7
MAP_ASPECT = 1.3

CLASS_ORDER = ('Aves', 'Amphibia', 'Mammalia')

REDBOOK_LABELS = {
    'uk': {'extinct': 'зниклий', 'extinct_in_wild': 'зниклий в природі', 'endangered': 'зникаючий',
           'vulnerable': 'вразливий', 'rare': 'рідкісний', 'not_evaluated': 'неоцінений',
           'data_deficient': 'недостатньо відомий'},
    'en': {'extinct': 'extinct', 'extinct_in_wild': 'extinct in the wild', 'endangered': 'endangered',
           'vulnerable': 'vulnerable', 'rare': 'rare', 'not_evaluated': 'not evaluated',
           'data_deficient': 'data deficient'},
}

MONTHS = {
    'uk': ('січ', 'лют', 'бер', 'кві', 'тра', 'чер', 'лип', 'сер', 'вер', 'жов', 'лис', 'гру'),
    'en': ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'),
}

# Report prose; see report_ct.py for why it is not in the gettext catalogue.
T = {
    'uk': {
        'title': 'Звіт акустичного моніторингу (PAM)',
        'period': 'Період: {start} – {end}',
        'generated': 'Згенеровано {date} на платформі biomon. Чернетка: числа обчислено автоматично, тлумачення додає автор.',
        'territory': 'Територія: {name}',
        'no_boundary': 'Межі території не задано; карти центровано за реєстраторами.',
        'h_summary': 'Загальні відомості',
        'h_rules': 'Як рахувалися дані',
        'rules': [
            'Детекційна доба: один вид на одному реєстраторі за одну календарну добу (київський час), якщо класифікатор (BirdNET) дав бал не нижче {thr:.2f}. Кілька детекцій виду за день дають одну детекційну добу.',
            'Детекції, які верифікатори відхилили, не враховано за будь-якого балу. Підтверджені верифікаторами враховано за будь-якого балу.',
            'Реєстраторо-доба: день, коли реєстратор зробив хоча б один запис. Тривалість записів наведено окремо в годинах.',
            'Частота: детекційні доби на 100 реєстраторо-діб, сумарно по всіх реєстраторах. Автоматичні визначення не перевірено поштучно: для рідкісних і схожих на голос видів частина детекцій може бути хибною.',
        ],
        'rules_verified': [
            'Детекційна доба: один вид на одному реєстраторі за одну календарну добу (київський час), якщо верифікатори підтвердили хоча б одну детекцію виду за цю добу. Кілька детекцій виду за день дають одну детекційну добу.',
            'Автоматичні детекції класифікатора (BirdNET) без підтвердження не враховано за будь-якого балу. Тому звіт показує мінімум підтвердженого, а не повний видовий склад: якщо виду немає у звіті, це не означає, що його немає на території.',
            'Реєстраторо-доба: день, коли реєстратор зробив хоча б один запис. Тривалість записів наведено окремо в годинах.',
            'Частота: підтверджені детекційні доби на 100 реєстраторо-діб, сумарно по всіх реєстраторах. Вона залежить від того, скільки записів перевірено, тож придатна лише для грубого порівняння.',
        ],
        'rule_min': 'У звіт увійшли види, що мають за період щонайменше {n} детекцій (окремих фрагментів запису), які відповідають правилам вище. Це стосується й видів Червоної книги.',
        'rule_blur': 'Координати реєстраторів у таблиці й на картах зміщено на {m} м, щоб не розкривати місця встановлення обладнання.',
        'mode_label': 'Відбір даних',
        'mode_verified': 'лише підтверджені верифікаторами',
        'mode_auto': 'автоматичні детекції, не перевірені поштучно',
        'unverified_warn': 'Увага: звіт побудовано на автоматичних детекціях класифікатора BirdNET, більшість із яких не перевірено людиною. Серед них є хибні, зокрема види, яких на території бути не може. Не переносьте видовий склад у Літопис природи чи інші офіційні документи без перевірки фахівцем.',
        'no_records_verified': 'За обраний період немає видів із потрібною кількістю підтверджених верифікаторами детекцій.',
        'facts': [
            ('n_locations', 'Реєстраторів (локацій) із записами'),
            ('n_inside', 'З них у межах території'),
            ('recorder_days', 'Реєстраторо-діб'),
            ('hours', 'Годин записів'),
            ('n_records', 'Детекційних діб'),
            ('n_species', 'Видів'),
            ('n_birds', 'з них птахів'),
            ('n_amphibians', 'з них земноводних'),
            ('n_bats', 'з них кажанів'),
            ('n_redbook', 'Видів Червоної книги України (2021)'),
            ('min_detections', 'Мінімум детекцій виду за період'),
            ('n_below_min', 'Видів, не показаних через цей мінімум'),
            ('threshold', 'Поріг балу класифікатора'),
        ],
        'h_effort': 'Зусилля',
        'effort_map': 'Локації реєстраторів. Розмір кружка пропорційний кількості реєстраторо-діб.',
        'effort_table': 'Зусилля і детекції по локаціях',
        'effort_cols': ['Локація', 'Широта', 'Довгота', 'Перша доба', 'Остання доба', 'Реєстр.-діб', 'Годин', 'Детекц. діб', 'Видів'],
        'effort_month': 'Реєстраторо-доби по місяцях',
        'effort_axis': 'Реєстраторо-діб',
        'h_species': 'Видовий склад',
        'species_table': 'Види, виявлені акустичним моніторингом',
        'species_cols': ['№', 'Вид', 'Латинська назва', 'ЧКУ', 'Детекц.', 'Детекц. діб', 'Локацій', 'На 100 реєстр.-діб', 'Підтв.'],
        'cat': {'Aves': 'Птахи', 'Amphibia': 'Земноводні', 'Mammalia': 'Ссавці (кажани)'},
        'top_chart': 'Види з найбільшою кількістю детекційних діб',
        'records_axis': 'Детекційних діб',
        'no_records': 'За обраний період немає видів, що відповідають правилам відбору.',
        'confirmed_note': '«Підтв.»: детекційні доби, у яких є детекція, підтверджена верифікаторами.',
        'h_redbook': 'Види Червоної книги України',
        'redbook_none': 'Видів Червоної книги України серед детекцій немає.',
        'redbook_table': 'Види Червоної книги України (наказ Мінприроди №29 від 19.01.2021)',
        'redbook_cols': ['Вид', 'Латинська назва', 'Категорія', 'Детекц. діб', 'Локацій', 'Підтв.', 'Перша', 'Остання'],
        'redbook_warn': 'Детекції рідкісних видів без підтвердження верифікаторами слід перевірити, перш ніж наводити їх як реєстрації.',
        'h_maps': 'Поширення видів',
        'maps_intro': 'Спершу карти всіх видів Червоної книги, далі решти з {n} видів з найбільшою кількістю детекційних діб. Сірі кружки: реєстратори без детекцій виду.',
        'species_map': '{name} ({latin}): детекційні доби по локаціях',
        'legend_with': 'детекційні доби виду',
        'legend_without': 'реєстратор без детекцій',
        'h_season': 'Сезонна динаміка',
        'season_chart': 'Детекційні доби на 100 реєстраторо-діб по місяцях',
        'rate_axis': 'На 100 реєстр.-діб',
        'h_diel': 'Добова активність',
        'diel_chart': 'Детекції за годиною доби на 10 годин записів у цю годину (київський час)',
        'diel_axis': 'На 10 год записів',
        'hour_axis': 'Година',
        'outside_note': '{n} з {total} реєстраторів лежать поза межами території.',
        'units': ('м', 'км'),
        'table_word': 'Таблиця',
        'figure_word': 'Рис.',
    },
    'en': {
        'title': 'Passive acoustic monitoring (PAM) report',
        'period': 'Period: {start} – {end}',
        'generated': 'Generated {date} on the biomon platform. Draft: numbers are computed automatically; interpretation is the author\'s.',
        'territory': 'Territory: {name}',
        'no_boundary': 'No territory boundary given; maps are centred on the recorders.',
        'h_summary': 'Overview',
        'h_rules': 'How the data were counted',
        'rules': [
            'Detection day: one species at one recorder on one calendar day (Kyiv time) with a classifier (BirdNET) score of at least {thr:.2f}. Several detections of a species on a day make one detection day.',
            'Detections rejected by verifiers never count, whatever their score. Detections confirmed by verifiers count at any score.',
            'Recorder-day: a day on which the recorder made at least one recording. Recording time is given separately in hours.',
            'Rate: detection days per 100 recorder-days, summed over all recorders. Automatic identifications are not checked one by one: for rare species and look-alike songs some detections may be false.',
        ],
        'rules_verified': [
            'Detection day: one species at one recorder on one calendar day (Kyiv time) on which verifiers confirmed at least one detection of the species. Several detections of a species on a day make one detection day.',
            'Automatic classifier (BirdNET) detections without confirmation are left out at any score. The report therefore shows the confirmed minimum, not the full species list: a species missing from the report may still occur on the territory.',
            'Recorder-day: a day on which the recorder made at least one recording. Recording time is given separately in hours.',
            'Rate: confirmed detection days per 100 recorder-days, summed over all recorders. It depends on how many recordings were checked, so use it for rough comparison only.',
        ],
        'rule_min': 'The report holds species with at least {n} detections (separate recording segments) in the period that pass the rules above. This applies to Red Data Book species too.',
        'rule_blur': 'Recorder coordinates in the table and on the maps are shifted by {m} m so as not to disclose where the equipment stands.',
        'mode_label': 'Data selection',
        'mode_verified': 'confirmed by verifiers only',
        'mode_auto': 'automatic detections, not checked one by one',
        'unverified_warn': "Caution: this report is built on automatic BirdNET detections, most of them not checked by a person. Some are false, including species that cannot occur on the territory. Do not copy the species list into the Chronicle of Nature or other official documents without a specialist's check.",
        'no_records_verified': 'No species with enough detections confirmed by verifiers in the selected period.',
        'facts': [
            ('n_locations', 'Recorders (locations) with recordings'),
            ('n_inside', 'of them inside the territory'),
            ('recorder_days', 'Recorder-days'),
            ('hours', 'Recording hours'),
            ('n_records', 'Detection days'),
            ('n_species', 'Species'),
            ('n_birds', 'of them birds'),
            ('n_amphibians', 'of them amphibians'),
            ('n_bats', 'of them bats'),
            ('n_redbook', 'Red Data Book of Ukraine (2021) species'),
            ('min_detections', 'Minimum detections of a species in the period'),
            ('n_below_min', 'Species left out by this minimum'),
            ('threshold', 'Classifier score threshold'),
        ],
        'h_effort': 'Effort',
        'effort_map': 'Recorder locations. Circle size is proportional to recorder-days.',
        'effort_table': 'Effort and detections per location',
        'effort_cols': ['Location', 'Latitude', 'Longitude', 'First day', 'Last day', 'Rec.-days', 'Hours', 'Det. days', 'Species'],
        'effort_month': 'Recorder-days per month',
        'effort_axis': 'Recorder-days',
        'h_species': 'Species',
        'species_table': 'Species detected by acoustic monitoring',
        'species_cols': ['No.', 'Species', 'Scientific name', 'RDBU', 'Det.', 'Det. days', 'Locations', 'Per 100 rec.-days', 'Conf.'],
        'cat': {'Aves': 'Birds', 'Amphibia': 'Amphibians', 'Mammalia': 'Mammals (bats)'},
        'top_chart': 'Species with the most detection days',
        'records_axis': 'Detection days',
        'no_records': 'No species pass the selection rules in the selected period.',
        'confirmed_note': '"Conf.": detection days holding a detection confirmed by verifiers.',
        'h_redbook': 'Red Data Book of Ukraine species',
        'redbook_none': 'No Red Data Book of Ukraine species among the detections.',
        'redbook_table': 'Red Data Book of Ukraine species (Ministry order No. 29 of 19.01.2021)',
        'redbook_cols': ['Species', 'Scientific name', 'Category', 'Det. days', 'Locations', 'Conf.', 'First', 'Last'],
        'redbook_warn': 'Detections of rare species not confirmed by verifiers should be checked before they are cited as records.',
        'h_maps': 'Species distribution',
        'maps_intro': 'Maps of every Red Data Book species first, then the rest of the {n} species with the most detection days. Grey circles: recorders without detections of the species.',
        'species_map': '{name} ({latin}): detection days per location',
        'legend_with': 'detection days of the species',
        'legend_without': 'recorder without detections',
        'h_season': 'Seasonal pattern',
        'season_chart': 'Detection days per 100 recorder-days by month',
        'rate_axis': 'Per 100 rec.-days',
        'h_diel': 'Diel activity',
        'diel_chart': 'Detections by hour of day per 10 recording hours in that hour (Kyiv time)',
        'diel_axis': 'Per 10 rec. hours',
        'hour_axis': 'Hour',
        'outside_note': '{n} of {total} recorders lie outside the territory.',
        'units': ('m', 'km'),
        'table_word': 'Table',
        'figure_word': 'Fig.',
    },
}


# ─── Data ─────────────────────────────────────────────────────────────────────

def _inst_condition(institution_id):
    return ("EXISTS (SELECT 1 FROM location_institutions li_r "
            "WHERE li_r.location_id = l.location_id AND li_r.institution_id = :report_inst)",
            {'report_inst': int(institution_id)})


def verified_view(data):
    """A view of ``data`` whose detections are only the days confirmed by verifiers."""
    detections = {}
    for lid, per in data.confirmed.items():
        kept = {sid: set(days) for sid, days in per.items() if days}
        if kept:
            detections[lid] = kept
    return replace(data, detections=detections, threshold=None)


def clamp_min_detections(value):
    """Minimum detections from the page, clamped to the slider range."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return MIN_DETECTIONS_DEFAULT
    return min(MIN_DETECTIONS_HIGH, max(MIN_DETECTIONS_LOW, value))


def drop_rare(data, n_detections, min_detections):
    """(view without species under the minimum, number of species left out).

    Only species that have detection days in ``data`` count as left out;
    ``summarize`` skips every species missing from ``data.species``.
    """
    present = {sid for per in data.detections.values() for sid, days in per.items() if days}
    out = {sid for sid in present if n_detections.get(sid, 0) < min_detections}
    if min_detections <= MIN_DETECTIONS_LOW or not out:
        return data, 0
    return replace(data, species={s: v for s, v in data.species.items() if s not in out}), len(out)


def blurred(data):
    """A view of ``data`` with the shifted points people without manager rights see."""
    locations = {}
    for lid, info in data.locations.items():
        lat, lon = coord_privacy.shown(False, info['lat'], info['lon'],
                                       info.get('lat_pub'), info.get('lon_pub'))
        locations[lid] = dict(info, lat=float(lat), lon=float(lon))
    return replace(data, locations=locations)


def count_verified(conn, institution_id, start, end, species_condition='TRUE', species_params=None,
                   min_detections=MIN_DETECTIONS_LOW):
    """(detection days, species, days before the minimum) confirmed by verifiers,
    counted as the verified report counts them."""
    cond, params = _inst_condition(institution_id)
    p = dict(params, **(species_params or {}), tz=ga.LOCAL_TZ, start=start, end=end,
             classes=list(ga.TAXON_GROUPS['all']), min_det=int(min_detections))
    local = "(r.datetime_start AT TIME ZONE :tz)"
    row = conn.execute(text(f"""
        SELECT COALESCE(SUM(days) FILTER (WHERE n >= :min_det), 0),
               COUNT(*) FILTER (WHERE n >= :min_det),
               COALESCE(SUM(days), 0)
        FROM (
        SELECT COUNT(DISTINCT (r.location_id, {local}::date)) AS days,
               COUNT(DISTINCT d.detection_id) AS n
        FROM detection_verification_map dvm
        JOIN detections d ON d.detection_id = dvm.detection_id
        JOIN recordings r ON r.recording_id = d.recording_id
        JOIN locations l ON l.location_id = r.location_id
        JOIN species s ON s.species_id = d.species_id
        WHERE dvm.verification_result = 1
          AND {cond}
          AND r.datetime_start IS NOT NULL
          AND {local}::date BETWEEN :start AND :end
          AND s.class = ANY(:classes)
          AND ({species_condition})
        GROUP BY d.species_id
        ) per_species
    """), p).fetchone()
    return int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)


def collect(conn, institution_id, start, end, threshold=ga.DEFAULT_THRESHOLD,
            species_condition='TRUE', species_params=None,
            score_sql='d.confidence', score_filter_sql='d.confidence >= :confidence',
            verified_only=False, min_detections=MIN_DETECTIONS_LOW, exact_coords=True):
    """Everything the report prints, as plain Python structures.

    ``exact_coords`` is False for a person who does not manage the institution:
    the report then prints the shifted points (coord_privacy.py).
    """
    cond, params = _inst_condition(institution_id)
    raw = ga.fetch_gap_data(conn, cond, params, start_date=start, end_date=end, taxon='all',
                            species_condition=species_condition, species_params=species_params,
                            score_sql=score_sql, score_filter_sql=score_filter_sql)
    data = verified_view(raw) if verified_only else ga.apply_threshold(raw, threshold)

    if not exact_coords:
        data = blurred(data)

    species_ids = sorted(data.species)
    meta = {}
    if species_ids:
        rows = conn.execute(text("""
            SELECT species_id, "class", order_rank, family, redbook2021
            FROM species WHERE species_id = ANY(:ids)
        """), {'ids': species_ids}).fetchall()
        for sid, cls, order_rank, family, rb in rows:
            meta[sid] = {'class': cls, 'order': order_rank, 'family': family, 'redbook': rb}

    # Diel: location-days per species and local hour with a detection above
    # the threshold (rejected ones out, confirmed ones in, as above), or with
    # a confirmed detection only. ``n_det``: the detections themselves, for the
    # minimum. Half a rounding step below the threshold, because scores are REAL
    # and gap_analysis compares them rounded (SCORE_DECIMALS).
    keep_sql = ("dvm.verification_result = 1" if verified_only else
                f"({score_filter_sql}) AND dvm.verification_result IS DISTINCT FROM 0 "
                "OR dvm.verification_result = 1")
    p = dict(params, **(species_params or {}), tz=ga.LOCAL_TZ, start=start, end=end,
             confidence=threshold - 0.5 * 10 ** -ga.SCORE_DECIMALS, ids=species_ids or [0])
    local = "((r.datetime_start + d.start_s * INTERVAL '1 second') AT TIME ZONE :tz)"
    rows = conn.execute(text(f"""
        SELECT d.species_id, EXTRACT(HOUR FROM {local})::int AS h,
               COUNT(DISTINCT (r.location_id, {local}::date)) AS n,
               COUNT(DISTINCT d.detection_id) AS n_det
        FROM detections d
        JOIN recordings r ON r.recording_id = d.recording_id
        JOIN locations l ON l.location_id = r.location_id
        JOIN species s ON s.species_id = d.species_id
        LEFT JOIN detection_verification_map dvm ON dvm.detection_id = d.detection_id
        WHERE ({keep_sql})
          AND {cond}
          AND (r.datetime_start AT TIME ZONE :tz)::date BETWEEN :start AND :end
          AND d.species_id = ANY(:ids)
          AND ({species_condition})
        GROUP BY 1, 2
    """), p).fetchall()
    diel = defaultdict(lambda: [0] * 24)
    n_detections = Counter()
    for sid, h, n, n_det in rows:
        n_detections[sid] += n_det
        if h is not None and 0 <= h < 24:
            diel[sid][h] += n

    data, n_below = drop_rare(data, n_detections, min_detections)
    report = summarize(data, meta, diel, n_detections)
    report['verified_only'] = bool(verified_only)
    report['exact_coords'] = bool(exact_coords)
    report['facts'].update(min_detections=min_detections, n_below_min=n_below)
    return report


def summarize(data, meta, diel, n_detections=None):
    """Pure: tables and series for the report from thresholded GapData."""
    recorder_days = sum(len(days) for days in data.effort_days.values())
    minutes = sum(sum(per.values()) for per in data.effort_minutes.values())
    hour_minutes = [0.0] * 24
    for per in data.hour_minutes.values():
        for h, m in enumerate(per):
            hour_minutes[h] += m

    records = Counter()
    confirmed = Counter()
    locations_of = defaultdict(set)
    first_last = {}
    by_month = defaultdict(Counter)
    for lid, per in data.detections.items():
        for sid, days in per.items():
            if sid not in data.species:
                continue
            records[sid] += len(days)
            confirmed[sid] += len(days & data.confirmed.get(lid, {}).get(sid, set()))
            locations_of[sid].add(lid)
            for d in days:
                by_month[sid][(d.year, d.month)] += 1
            lo, hi = min(days), max(days)
            old = first_last.get(sid)
            first_last[sid] = (min(lo, old[0]), max(hi, old[1])) if old else (lo, hi)

    effort_month = Counter()
    for days in data.effort_days.values():
        for d in days:
            effort_month[(d.year, d.month)] += 1

    loc_rows = []
    for lid, info in data.locations.items():
        days = data.effort_days.get(lid, set())
        if not days:
            continue
        per = data.detections.get(lid, {})
        loc_rows.append({
            'id': lid, 'name': info['name'], 'lat': info['lat'], 'lon': info['lon'],
            'first': min(days), 'last': max(days), 'recorder_days': len(days),
            'hours': sum(data.effort_minutes.get(lid, {}).values()) / 60.0,
            'records': sum(len(v) for sid, v in per.items() if sid in data.species),
            'n_species': sum(1 for sid in per if sid in data.species),
            # A territory centroid counts in every total but is not drawn on a map
            # (coord_quality.py).
            'precise': info.get('precise', True),
        })
    loc_rows.sort(key=lambda r: r['name'] or '')

    species_rows = []
    for sid, n in records.items():
        info = data.species[sid]
        m = meta.get(sid, {})
        hourly = diel.get(sid, [0] * 24)
        species_rows.append({
            'id': sid, 'name_uk': info['name_uk'], 'name_en': info['name_en'],
            'latin': info['scientific'], 'category': m.get('class') or 'other',
            'class': m.get('class'), 'order': m.get('order'), 'family': m.get('family'),
            'redbook': m.get('redbook'), 'records': n, 'confirmed': confirmed[sid],
            'n_locations': len(locations_of[sid]),
            'detections': (n_detections or {}).get(sid),
            'rate': (100.0 * n / recorder_days) if recorder_days else None,
            'first': first_last[sid][0], 'last': first_last[sid][1],
            'locations': {lid: len(data.detections[lid][sid]) for lid in locations_of[sid]},
            'by_month': dict(by_month[sid]),
            'diel': list(hourly),
            'diel_rate': [(600.0 * hourly[h] / hour_minutes[h]) if hour_minutes[h] else 0.0
                          for h in range(24)],
        })
    species_rows.sort(key=lambda r: (-r['records'], r['latin']))

    return {
        'locations': loc_rows,
        'species': species_rows,
        'effort_month': dict(effort_month),
        'facts': {
            'n_locations': len(loc_rows),
            'recorder_days': recorder_days,
            'hours': round(minutes / 60.0),
            'n_records': sum(records.values()),
            'n_species': len(species_rows),
            'n_birds': sum(1 for r in species_rows if r['category'] == 'Aves'),
            'n_amphibians': sum(1 for r in species_rows if r['category'] == 'Amphibia'),
            'n_bats': sum(1 for r in species_rows if r['category'] == 'Mammalia'),
            'n_redbook': sum(1 for r in species_rows if r['redbook']),
            'threshold': f'{data.threshold:.2f}' if data.threshold is not None else '',
        },
    }


def month_keys(start, end):
    out = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


# ─── Figures ──────────────────────────────────────────────────────────────────

def _map_figure(extent, tiles, boundary, draw, units=('m', 'km')):
    fig = rk.new_figure(MAP_WIDTH_IN, MAP_WIDTH_IN / MAP_ASPECT)
    ax = fig.add_axes([0, 0, 1, 1])
    rk.draw_map(ax, extent, tiles=tiles, boundary=boundary, units=units)
    draw(ax)
    return rk.figure_png(fig)


def _coord_cell(row, key):
    """Coordinate for the effort table; '≈' marks a territory centroid."""
    value = f"{row[key]:.5f}"
    return value if row.get('precise', True) else '≈' + value


def _mapped(report):
    """Locations placed on maps: only points measured on site (coord_quality.py)."""
    return [r for r in report['locations'] if r.get('precise', True)]


def effort_map(report, extent, tiles, boundary, t):
    locs = _mapped(report)

    def draw(ax):
        if not locs:
            return
        xs, ys = zip(*[rk.to_mercator(r['lon'], r['lat']) for r in locs])
        ax.scatter(xs, ys, s=rk.point_sizes([r['recorder_days'] for r in locs]), c='#00695c',
                   alpha=0.75, edgecolors='white', linewidths=0.8, zorder=4)
        vmax = max(r['recorder_days'] for r in locs) or 1
        handles = [ax.scatter([], [], s=rk.point_sizes([v, vmax])[0], c='#00695c', alpha=0.75,
                              edgecolors='white', label=str(v))
                   for v in sorted({max(1, round(vmax / 4)), max(1, round(vmax / 2)), vmax})]
        ax.legend(handles=handles, title=t['effort_axis'], loc='upper left', fontsize=7,
                  title_fontsize=7, framealpha=0.85, labelspacing=1.2, borderpad=0.8)
    return _map_figure(extent, tiles, boundary, draw, t['units'])


def species_map(report, row, extent, tiles, boundary, t):
    locs = _mapped(report)

    def draw(ax):
        hit = row['locations']
        empty = [rk.to_mercator(r['lon'], r['lat']) for r in locs if r['id'] not in hit]
        if empty:
            xs, ys = zip(*empty)
            ax.scatter(xs, ys, s=14, facecolors='white', edgecolors='#757575', linewidths=0.8,
                       zorder=3, label=t['legend_without'])
        with_rec = [r for r in locs if r['id'] in hit]
        if with_rec:
            xs, ys = zip(*[rk.to_mercator(r['lon'], r['lat']) for r in with_rec])
            ax.scatter(xs, ys, s=rk.point_sizes([hit[r['id']] for r in with_rec]), c='#c62828',
                       alpha=0.8, edgecolors='white', linewidths=0.8, zorder=4,
                       label=t['legend_with'])
        ax.legend(loc='upper left', fontsize=7, framealpha=0.85)
    return _map_figure(extent, tiles, boundary, draw, t['units'])


def bar_chart(labels, values, xlabel, horizontal=True, height=None, color='#00695c'):
    fig = rk.new_figure(6.7, height or max(2.2, 0.28 * len(labels) + 0.8))
    ax = fig.add_subplot(111)
    if horizontal:
        pos = list(range(len(labels)))[::-1]
        ax.barh(pos, values, color=color)
        ax.set_yticks(pos)
        ax.set_yticklabels(labels, fontsize=8)
        ax.set_xlabel(xlabel, fontsize=8)
        for p_, v in zip(pos, values):
            ax.text(v, p_, f' {v}', va='center', fontsize=7)
    else:
        ax.bar(range(len(labels)), values, color=color)
        ax.set_xticks(range(len(labels)))
        ax.set_xticklabels(labels, fontsize=7, rotation=90 if len(labels) > 14 else 0)
        ax.set_ylabel(xlabel, fontsize=8)
    ax.tick_params(labelsize=7)
    for side in ('top', 'right'):
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    return rk.figure_png(fig)


def redbook_first(species, limit):
    """Every Red Data Book species, then the most frequent others up to ``limit`` in all."""
    red = [r for r in species if r['redbook']]
    return red + [r for r in species if not r['redbook']][:max(0, limit - len(red))]


def _chunks(rows, size):
    return [rows[i:i + size] for i in range(0, len(rows), size)]


def species_label(row, lang):
    return row['name_en'] if lang == 'en' else row['name_uk']


def month_label(key, lang, multi_year):
    y, m = key
    name = MONTHS[lang][m - 1]
    return f'{name} {str(y)[2:]}' if multi_year else name


def season_chart(report, rows, months, lang, t):
    fig = rk.new_figure(6.7, 3.2)
    ax = fig.add_subplot(111)
    effort = report['effort_month']
    multi = len({y for y, _m in months}) > 1
    x = list(range(len(months)))
    for row in rows:
        ys = [(100.0 * row['by_month'].get(k, 0) / effort[k]) if effort.get(k) else float('nan')
              for k in months]
        ax.plot(x, ys, marker='o', markersize=3, linewidth=1.4, label=species_label(row, lang))
    ax.set_xticks(x)
    ax.set_xticklabels([month_label(k, lang, multi) for k in months], fontsize=7,
                       rotation=90 if len(months) > 14 else 0)
    ax.set_ylabel(t['rate_axis'], fontsize=8)
    ax.tick_params(labelsize=7)
    ax.legend(fontsize=7, ncol=2, frameon=False)
    for side in ('top', 'right'):
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    return rk.figure_png(fig)


def diel_chart(rows, lang, t):
    n = len(rows)
    cols = 2
    nrows = (n + 1) // cols
    fig = rk.new_figure(6.7, 1.9 * nrows + 0.3)
    for i, row in enumerate(rows):
        ax = fig.add_subplot(nrows, cols, i + 1)
        ax.bar(range(24), row['diel_rate'], color='#6a1b9a', width=0.85)
        ax.set_title(species_label(row, lang), fontsize=8)
        ax.set_xticks([0, 6, 12, 18, 23])
        ax.set_xlim(-0.6, 23.6)
        ax.tick_params(labelsize=7)
        for side in ('top', 'right'):
            ax.spines[side].set_visible(False)
        if i % cols == 0:
            ax.set_ylabel(t['diel_axis'], fontsize=7)
        if i >= n - cols:
            ax.set_xlabel(t['hour_axis'], fontsize=7)
    fig.tight_layout()
    return rk.figure_png(fig)


def _fmt_date(d):
    return d.strftime('%d.%m.%Y') if d else ''


def _fmt_rate(v, lang='uk'):
    """Rate with the decimal separator of the report language (comma in Ukrainian)."""
    if v is None:
        return ''
    out = f'{v:.2f}' if v < 10 else f'{v:.1f}'
    return out.replace('.', ',') if lang != 'en' else out


def _names_for(w, species):
    """Latin names in italics, Red Data Book species in red, everywhere in the text."""
    w.set_names(latin=[r['latin'] for r in species],
                red=[n for r in species if r['redbook'] for n in (r['latin'], r['name_uk'], r['name_en'])])


# ─── Document ─────────────────────────────────────────────────────────────────

def write_docx(report, path, *, lang, institution_name, start, end, boundary=None,
               boundary_name=None, tiles=None, progress=None, threshold=ga.DEFAULT_THRESHOLD):
    """Write the DOCX for a computed ``report`` (output of ``collect``)."""
    verified = bool(report.get('verified_only'))
    lang = 'en' if lang == 'en' else 'uk'
    t = T[lang]
    progress = progress or (lambda *a, **k: None)
    w = rk.DocxWriter(table_word=t['table_word'], figure_word=t['figure_word'])
    _names_for(w, report['species'])
    facts = dict(report['facts'])
    points = [(r['lon'], r['lat']) for r in _mapped(report)]
    inside = rk.points_inside(boundary, points)
    if inside is not None:
        facts['n_inside'] = inside
    if verified:
        facts.pop('threshold', None)
    fact_rows = [(label, facts[key]) for key, label in t['facts'] if key in facts]
    fact_rows.append((t['mode_label'], t['mode_verified'] if verified else t['mode_auto']))

    subtitle = [institution_name, t['period'].format(start=_fmt_date(start), end=_fmt_date(end))]
    if boundary is not None:
        if boundary_name:
            subtitle.append(t['territory'].format(name=boundary_name))
    else:
        subtitle.append(t['no_boundary'])
    w.title(t['title'], subtitle)
    w.para(t['generated'].format(date=date.today().strftime('%d.%m.%Y')), italic=True, size=11)
    if not verified:
        w.para(t['unverified_warn'], bold=True)

    w.heading(t['h_summary'])
    w.table(t['h_summary'].split('. ', 1)[-1], None,
            fact_rows,
            col_widths_cm=[11, 4])
    if inside is not None and points and inside < len(points):
        w.para(t['outside_note'].format(n=len(points) - inside, total=len(points)))
    w.heading(t['h_rules'], level=2)
    rules = [r.format(thr=threshold) for r in t['rules_verified' if verified else 'rules']]
    if facts.get('min_detections', MIN_DETECTIONS_LOW) > MIN_DETECTIONS_LOW:
        rules.append(t['rule_min'].format(n=facts['min_detections']))
    if not report.get('exact_coords', True):
        rules.append(t['rule_blur'].format(m=coord_privacy.BLUR_DISTANCE_M))
    w.bullets(rules)
    progress(30)

    extent = rk.map_extent(boundary, points, aspect=MAP_ASPECT)

    w.heading(t['h_effort'])
    if _mapped(report):
        w.figure(effort_map(report, extent, tiles, boundary, t), t['effort_map'])
    progress(40)
    w.table(t['effort_table'], t['effort_cols'], [
        (r['name'], _coord_cell(r, 'lat'), _coord_cell(r, 'lon'), _fmt_date(r['first']), _fmt_date(r['last']),
         r['recorder_days'], f"{r['hours']:.0f}", r['records'], r['n_species'])
        for r in report['locations']
    ], col_widths_cm=[3.6, 1.6, 1.6, 1.9, 1.9, 1.5, 1.4, 1.6, 1.1], font_size=9)
    months = month_keys(start, end)
    multi = len({y for y, _m in months}) > 1
    w.figure(bar_chart([month_label(k, lang, multi) for k in months],
                       [report['effort_month'].get(k, 0) for k in months],
                       t['effort_axis'], horizontal=False, height=2.6), t['effort_month'])

    species = report['species']
    w.heading(t['h_redbook'])
    red = [r for r in species if r['redbook']]
    if not red:
        w.para(t['redbook_none'])
    else:
        w.table(t['redbook_table'], t['redbook_cols'], [
            (species_label(r, lang), r['latin'], REDBOOK_LABELS[lang].get(r['redbook'], r['redbook']),
             r['records'], r['n_locations'], r['confirmed'] or '', _fmt_date(r['first']),
             _fmt_date(r['last']))
            for r in sorted(red, key=rk.systematic_key)
        ], col_widths_cm=[2.9, 2.95, 2.15, 1.5, 1.75, 1.4, 2.2, 2.2], font_size=10,
            note=None if verified else t['redbook_warn'], red_rows=range(len(red)), name_cols=(0, 1))

    w.heading(t['h_species'])
    if not species:
        w.para(t['no_records_verified' if verified else 'no_records'])
    else:
        rows, n, groups, reds = [], 0, [], []
        cats = CLASS_ORDER + tuple(sorted({r['category'] for r in species} - set(CLASS_ORDER)))
        for cat in cats:
            group = sorted((r for r in species if r['category'] == cat), key=rk.systematic_key)
            if not group:
                continue
            groups.append(len(rows))
            rows.append(('', t['cat'].get(cat, cat), '', '', '', '', '', '', ''))
            for r in group:
                n += 1
                if r['redbook']:
                    reds.append(len(rows))
                rows.append((n, species_label(r, lang), r['latin'],
                             REDBOOK_LABELS[lang].get(r['redbook'], '') if r['redbook'] else '',
                             '' if r['detections'] is None else r['detections'],
                             r['records'], r['n_locations'], _fmt_rate(r['rate'], lang),
                             r['confirmed'] or ''))
        w.table(t['species_table'], t['species_cols'], rows,
                col_widths_cm=[0.9, 3.1, 3.1, 2.15, 1.5, 1.5, 1.75, 1.5, 1.5], font_size=10,
                note=t['confirmed_note'], group_rows=groups, red_rows=reds, name_cols=(1, 2))
        top = species[:TOP_CHART_SPECIES]
        w.figure(bar_chart([species_label(r, lang) for r in top], [r['records'] for r in top],
                           t['records_axis']), t['top_chart'])
    progress(50)

    if species:
        top_maps = species[:MAX_SPECIES_MAPS]
        mapped = red + [r for r in top_maps if not r['redbook']]
        w.heading(t['h_maps'])
        w.para(t['maps_intro'].format(n=len(top_maps)))
        for i, row in enumerate(mapped):
            w.figure(species_map(report, row, extent, tiles, boundary, t),
                     t['species_map'].format(name=species_label(row, lang), latin=row['latin']))
            progress(50 + 35 * (i + 1) / len(mapped))

        w.heading(t['h_season'])
        for rows in _chunks(redbook_first(species, SEASON_SPECIES), SEASON_SPECIES):
            w.figure(season_chart(report, rows, months, lang, t), t['season_chart'])

        diel_rows = redbook_first([r for r in species if sum(r['diel'])], DIEL_SPECIES)
        if diel_rows:
            w.heading(t['h_diel'])
            for rows in _chunks(diel_rows, DIEL_SPECIES):
                w.figure(diel_chart(rows, lang, t), t['diel_chart'])
    progress(95)
    w.save(path)
    return path
