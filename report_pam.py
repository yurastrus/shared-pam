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
* a species whose verified detections show the score at which 95 % are right has
  that score as its threshold (``report_thresholds.py``), the rest use the one
  from the page; species mostly rejected by verifiers are marked ‡;
* arrival and vocal activity dates: ``report_phenology.py``;
* Red Data Book species enter only with a confirmed detection (user's decision
  2026-12-31) and come first: own section before the species list, first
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
from . import report_compare as rc
from . import report_kit as rk
from . import report_metrics as rm
from . import report_phenology as rp
from . import report_thresholds as rt

MAX_SPECIES_MAPS = 12
# Slider "at least N detections of a species in the period".
MIN_DETECTIONS_LOW, MIN_DETECTIONS_HIGH, MIN_DETECTIONS_DEFAULT = 1, 100, 5
# Fewer verified detection days than this: the page warns that the verified
# report will be thin and offers to build from all detections instead.
VERIFIED_FEW_DAYS = 20
TOP_CHART_SPECIES = 20
SEASON_SPECIES = 6      # per chart; more Red Data Book species = more charts
DIEL_SPECIES = 6
ACTIVITY_SPECIES = 15    # vocal activity table; Red Data Book species and amphibians always
COMPARE_SPECIES = 12     # species with yearly distances and index charts
MAX_TABLE_YEARS = rc.MAX_TABLE_YEARS      # columns of the yearly tables
TEXT_MIN_DAYS = 10       # detection days before a species text speaks of months and hours
PEAK_EFFORT_SHARE = 0.25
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

MONTHS_FULL = {
    'uk': ('січень', 'лютий', 'березень', 'квітень', 'травень', 'червень', 'липень', 'серпень',
           'вересень', 'жовтень', 'листопад', 'грудень'),
    'en': ('January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
           'September', 'October', 'November', 'December'),
}

# Report prose; see report_ct.py for why it is not in the gettext catalogue.
T = {
    'uk': {
        'title': 'Звіт акустичного моніторингу (PAM)',
        'period': 'Період: {start} – {end}',
        'generated': 'Згенеровано {date} на платформі biomon. Чернетка: числа обчислено автоматично, тлумачення додає автор.',
        'territory': 'Територія: {name}',
        'no_boundary': 'Межі території не задано; карти центровано за реєстраторами.',
        'h_summary': 'Основні факти',
        'h_rules': 'Як рахувалися дані',
        'rules': [
            'Детекційна доба: один вид на одному реєстраторі за одну календарну добу (київський час), якщо класифікатор дав бал не нижче порогу (загальний поріг {thr}). Кілька детекцій виду за день дають одну детекційну добу.',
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
            ('n_redbook_unconfirmed', 'Видів Червоної книги без підтвердження, не показаних у звіті'),
            ('threshold', 'Поріг балу класифікатора'),
        ],
        'h_effort': 'Зусилля і якість даних',
        'effort_map': 'Локації реєстраторів. Розмір кружка пропорційний кількості реєстраторо-діб.',
        'effort_table': 'Зусилля і детекції по локаціях',
        'effort_cols': ['Локація', 'Широта', 'Довгота', 'Перша доба', 'Остання доба', 'Реєстр.-діб', 'Годин', 'Детекц. діб', 'Видів'],
        'effort_month': 'Реєстраторо-доби по місяцях',
        'effort_axis': 'Реєстраторо-діб',
        'h_species': 'Видовий склад',
        'species_table': 'Види, виявлені акустичним моніторингом',
        'cat': {'Aves': 'Птахи', 'Amphibia': 'Земноводні', 'Mammalia': 'Ссавці (кажани)'},
        'top_chart': 'Види з найбільшою кількістю детекційних діб',
        'records_axis': 'Детекційних діб',
        'no_records': 'За обраний період немає видів, що відповідають правилам відбору.',
        'confirmed_note': '«Підтв.»: детекційні доби, у яких є детекція, підтверджена верифікаторами.',
        'h_redbook': 'Види Червоної книги України',
        'redbook_none': 'Видів Червоної книги України серед підтверджених детекцій немає.',
        'redbook_table': 'Види Червоної книги України (наказ Мінприроди №29 від 19.01.2021)',
        'maps_intro': 'Спершу карти всіх видів Червоної книги, далі решти з {n} видів з найбільшою кількістю детекційних діб. Зафарбовані кружки: локації з видом, порожні: реєстратор працював, але вид там не виявлено або виявлено лише одного дня.',
        'species_map': '{name} ({latin}): детекційні доби по локаціях',
        'legend_with': 'детекційні доби виду',
        'legend_without': 'працював, вид не виявлено',
        'season_chart': 'Детекційні доби на 100 реєстраторо-діб по місяцях',
        'rate_axis': 'На 100 реєстр.-діб',
        'diel_chart': 'Детекції за годиною доби на 10 годин записів у цю годину (київський час)',
        'diel_axis': 'На 10 год записів',
        'hour_axis': 'Година',
        'outside_note': '{n} з {total} реєстраторів лежать поза межами території.',
        'h_main': 'Акустичний моніторинг',
        'h_distribution': 'Поширення видів',
        'h_activity': 'Сезонна і добова активність',
        'h_compare': 'Порівняння з минулими роками',
        'mode_compare': 'Режим: порівняння з минулими роками ({first}–{last})',
        'mode_single': 'Режим: лише обраний період',
        'rule_present': 'Локація з видом: реєстратор, де вид виявлено щонайменше у 2 різні доби або де його детекцію підтвердив верифікатор. Поодинокі автоматичні детекції локацією не вважаються, тому в таблиці можливе число 0.',
        'rule_share': 'Частка локацій: скільки реєстраторів виявили вид, серед тих, що працювали щонайменше 10 діб. Якщо таких реєстраторів менше ніж 5, частку не наведено (риска).',
        'rule_distance': 'Відстані (км, по прямій) пораховано між локаціями з видом: до найближчої сусідньої (найменша, середня, найбільша) і між двома найвіддаленішими. Для однієї локації відстань не визначається. Локації без точних координат не враховано.',
        'rule_distance_blur': 'Відстані пораховано за зміщеними координатами, тож вони можуть відрізнятися від справжніх до {m} м.',
        'rule_redbook': 'Види Червоної книги України наведено, лише якщо верифікатори підтвердили хоча б одну детекцію за період.',
        'lead_effort': 'За період працювало {n} реєстраторів, разом {days} реєстраторо-діб і {hours} годин записів (табл. {{tab:effort}}).',
        'lead_species': 'Виявлено видів: {n}, з них птахів {birds}, земноводних {amphibians}, кажанів {bats} (табл. {{tab:species}}).',
        'lead_species_verified': 'Підтверджено верифікаторами видів: {n}, з них птахів {birds}, земноводних {amphibians}, кажанів {bats} (табл. {{tab:species}}).',
        'lead_redbook': 'Види Червоної книги України ({n}): {names} (табл. {{tab:redbook}}).',
        'lead_redbook_item': '{name}, локацій {k}',
        'lead_wide': 'Найпоширеніші види за часткою локацій: {names}.',
        'lead_compare': 'Порівняння з минулими роками наведено в табл. {{tab:cmp_effort}} і {{tab:cmp_species}}.',
        'lead_cols': ['Вид', 'Латинська назва', 'ЧКУ', 'Локацій', 'Частка локацій, %', 'Між сусідніми локаціями, км: мін / сер / макс', 'Найбільша відстань, км'],
        'species_rate_cols': ['Детекц.', 'Детекц. діб', 'На 100 реєстр.-діб', 'Підтв.'],
        'redbook_rate_cols': ['Детекц. діб', 'Підтв.', 'Перша', 'Остання'],
        'undefined': 'не визначається',
        'network': 'Для порівняння: усі {n} локацій реєстраторів стоять на відстані {lo} / {mean} / {hi} км від найближчої сусідньої (найменша / середня / найбільша), найвіддаленіші дві розділяє {largest} км. Відстані між локаціями виду варто читати разом із цими: вони не можуть бути меншими, ніж дозволяє розташування мережі.',
        'cmp_intro': 'Порівнюється однаковий календарний проміжок кожного року: {span}. Для всіх років узято автоматичні детекції з балом не нижче порогу (загальний {thr}, для деяких видів власний) і підтверджені верифікаторами, без відхилених.',
        'cmp_auto': 'Автоматичні детекції не перевірено поштучно.',
        'cmp_auto_verified': 'Перелік видів складають лише підтверджені верифікаторами хоча б в одному з років, а їхні показники за роками пораховано з автоматичних детекцій, не перевірених поштучно: обсяг перевірки різниться між роками більше, ніж сама природа. Тому числа тут більші, ніж у решті звіту.',
        'cmp_mixed': 'Увага: різні роки оброблено різними версіями класифікатора ({list}). Частина різниці між роками може походити від цього, а не від змін у природі. Видів, яких це стосується: {n}.',
        'cmp_not_analysed': 'Не всі роки оброблено всіма класифікаторами: {list}. Для видів, яких знаходить лише такий класифікатор, у ці роки стоїть риска: вид там не шукали, а не «не виявили».',
        'cmp_not_analysed_item': '{year}: без {names}',
        'rule_classifiers': 'Записи за період опрацьовано класифікаторами: {names}.',
        'rule_no_frognet': 'FrogNET до цих записів не застосовували, тому відсутність земноводних у звіті нічого не означає.',
        'cmp_effort_table': 'Зусилля за роками',
        'cmp_effort_cols': ['Період', 'Реєстра-торів', 'З них ≥ 10 діб', 'Реєстр.-діб', 'Годин', 'Спільних зі звітним локацій', 'До сусідньої локації, км: мін / сер / макс'],
        'cmp_effort_note': '* мале зусилля: менше 5 реєстраторів, що працювали щонайменше 10 діб, або менше чверті реєстраторо-діб найповнішого року. Такі роки на висновки не придатні. Риска: моніторингу не було.',
        'cmp_species_table': 'Види за роками: частка локацій, % / детекційних діб на 100 реєстраторо-діб',
        'cmp_change': 'Звітний період проти {base}',
        'cmp_species_note': 'Риска замість року: моніторингу не було або вид того року не шукали; риска замість частки: замало реєстраторів. † детекцій менше за мінімум ({n}). «У межах похибки»: 95-відсоткові інтервали частоти двох років перекриваються. «Вища» і «нижча» стосуються частоти детекцій, а не чисельності виду. Види Червоної книги наведено, якщо верифікатори підтвердили їх хоча б в одному з порівнюваних років.',
        'cmp_years_cut': 'У таблиці останні {n} років; раніші враховано в переліках нових і не виявлених видів.',
        'verdict': {'higher': 'вища', 'lower': 'нижча', 'within': 'у межах похибки'},
        'verdict_none': 'недостатньо даних',
        'cmp_dist_table': 'Локації з видом за роками: кількість; середня відстань до сусідньої / найбільша, км',
        'cmp_dist_note': 'Наведено види Червоної книги України і {n} найчастіших видів.',
        'cmp_new': 'Виявлені цього року вперше за роки порівняння ({n}): {names}.',
        'cmp_missing': 'Виявлені раніше, але не цього року ({n}): {names}.',
        'cmp_lists_note': 'Поява чи відсутність виду в переліку залежить і від зусилля, і від розташування реєстраторів, тож сама собою не означає, що вид з\'явився чи зник.',
        'cmp_no_new': 'Видів, виявлених уперше за роки порівняння, немає.',
        'cmp_no_missing': 'Усі види попередніх років виявлено й цього року.',
        'cmp_chart': 'Детекційні доби на 100 реєстраторо-діб за роками; смуга показує 95-відсотковий інтервал (бутстреп за реєстраторами), порожні кружки позначають роки з малим зусиллям',
        'cmp_absent': {'no_data': 'Порівняння з минулими роками немає: за такий самий проміжок попередніх років записів немає.',
                       'too_long': 'Порівняння з минулими роками немає: обраний період довший за рік.'},
        'h_phenology': 'Приліт і голосова активність',
        'phen_intro': 'Початок: перша доба сталої голосової активності, коли за 7 діб щонайменше у 3 з них було від 3 детекцій виду на всіх реєстраторах разом. Поодинокі ранні детекції датою не вважаються. Дати пораховано з автоматичних детекцій, не перевірених поштучно.',
        'phen_marks': 'Позначки. «≤»: не пізніше, бо перед цією датою реєстраторів працювало вдвічі менше або не було зовсім, тож вид міг бути й раніше; «≥»: не раніше, бо після цієї дати реєстраторів працювало вдвічі менше. «?»: сумнівна дата (задовго до основної активності виду або вид, автоматичні визначення якого часто хибні). «(п)»: протягом 14 діб від дати є детекція, підтверджена верифікаторами.',
        'arrivals_table': 'Дати прильоту за голосом і час голосової активності',
        'arrivals_note': 'Лише види, що регулярно прилітають на літо й не чутні тут у грудні та січні. Риска: сталої активності не виявлено, запису не було або перша активність не схожа на приліт (вид чутно ще до початку періоду або вперше після 31 травня). Остання доба означає кінець співу, а не відліт.',
        'arrivals_none': 'Дат прильоту за цей період визначити не можна: літні птахи або не мали сталої голосової активності, або вже співали, коли почався період.',
        'activity_table': 'Голосова активність інших видів за звітний період',
        'activity_cols': ['Вид', 'Початок', 'Найактивніший тиждень', 'Кінець', 'Діб з детекціями'],
        'arrival_cols': ['Найактивніший тиждень', 'Остання доба'],
        'activity_note': 'Наведено види Червоної книги України, земноводних і найчастіші з решти. Тиждень найбільшої активності: найбільше детекцій на реєстраторо-добу. Червонокнижні види без сталої активності до таблиці не входять.',
        'phen_before': 'ще до періоду', 'phen_after': 'і після періоду', 'phen_confirmed': '(п)',
        'phen_not_found': 'Сталої голосової активності жодного виду за період не виявлено.',
        'rule_own_threshold': 'Для {n} видів застосовано власний поріг балу, за якого, судячи з перевірених записів, правильні щонайменше 95 % визначень (але не нижче {floor}): {names}. Для решти діє загальний поріг {thr}.',
        'rule_unreliable': '‡ за перевіреними записами платформи більшість автоматичних визначень виду з таким балом хибні (підтверджено з перевірених): {names}. Наявність цих видів треба підтвердити прослуховуванням.',
        'sp_where': '{name}: локацій {k} з {n}{share}, детекційних діб {days} ({rate} на 100 реєстраторо-діб), з них підтверджено {confirmed}.',
        'sp_where_verified': '{name}: локацій {k} з {n}{share}, підтверджених детекційних діб {days} ({rate} на 100 реєстраторо-діб).',
        'sp_share': ' (частка {share} %)',
        'sp_season': 'Найчастіше виявляли в такі місяці: {months}.',
        'sp_hours': 'Найбільше детекцій на годину запису було о {hour}:00–{next}:00.',
        'sp_arrival': 'Приліт за голосом: {date}.',
        'sp_change': 'Порівняно з {base} р. частота детекцій{auto} {verdict} ({now} проти {before} на 100 реєстраторо-діб).',
        'sp_within': 'Різниця частоти детекцій{auto} з {base} р. у межах похибки ({now} проти {before} на 100 реєстраторо-діб).',
        'sp_auto': ' (автоматичних, для обох років)',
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
        'h_summary': 'Main facts',
        'h_rules': 'How the data were counted',
        'rules': [
            'Detection day: one species at one recorder on one calendar day (Kyiv time) with a classifier score at or above the threshold (common threshold {thr}). Several detections of a species on a day make one detection day.',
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
            ('n_redbook_unconfirmed', 'Red Data Book species without confirmation, not shown'),
            ('threshold', 'Classifier score threshold'),
        ],
        'h_effort': 'Effort and data quality',
        'effort_map': 'Recorder locations. Circle size is proportional to recorder-days.',
        'effort_table': 'Effort and detections per location',
        'effort_cols': ['Location', 'Latitude', 'Longitude', 'First day', 'Last day', 'Rec.-days', 'Hours', 'Det. days', 'Species'],
        'effort_month': 'Recorder-days per month',
        'effort_axis': 'Recorder-days',
        'h_species': 'Species',
        'species_table': 'Species detected by acoustic monitoring',
        'cat': {'Aves': 'Birds', 'Amphibia': 'Amphibians', 'Mammalia': 'Mammals (bats)'},
        'top_chart': 'Species with the most detection days',
        'records_axis': 'Detection days',
        'no_records': 'No species pass the selection rules in the selected period.',
        'confirmed_note': '"Conf.": detection days holding a detection confirmed by verifiers.',
        'h_redbook': 'Red Data Book of Ukraine species',
        'redbook_none': 'No Red Data Book of Ukraine species among the confirmed detections.',
        'redbook_table': 'Red Data Book of Ukraine species (Ministry order No. 29 of 19.01.2021)',
        'maps_intro': 'Maps of every Red Data Book species first, then the rest of the {n} species with the most detection days. Filled circles: locations with the species; hollow ones: the recorder worked, but the species was not detected there or only on a single day.',
        'species_map': '{name} ({latin}): detection days per location',
        'legend_with': 'detection days of the species',
        'legend_without': 'worked, species not found',
        'season_chart': 'Detection days per 100 recorder-days by month',
        'rate_axis': 'Per 100 rec.-days',
        'diel_chart': 'Detections by hour of day per 10 recording hours in that hour (Kyiv time)',
        'diel_axis': 'Per 10 rec. hours',
        'hour_axis': 'Hour',
        'outside_note': '{n} of {total} recorders lie outside the territory.',
        'h_main': 'Acoustic monitoring',
        'h_distribution': 'Species distribution',
        'h_activity': 'Seasonal and diel activity',
        'h_compare': 'Comparison with earlier years',
        'mode_compare': 'Mode: comparison with earlier years ({first}–{last})',
        'mode_single': 'Mode: selected period only',
        'rule_present': 'Location with a species: a recorder where the species was detected on at least 2 different days, or where a verifier confirmed a detection. Single automatic detections do not make a location, so the table may show 0.',
        'rule_share': 'Share of locations: how many recorders found the species, among those that worked at least 10 days. With fewer than 5 such recorders no share is given (dash).',
        'rule_distance': 'Distances (km, straight line) are between locations with the species: to the nearest neighbour (smallest, mean, largest) and between the two farthest apart. One location has no distance. Locations without exact coordinates are left out.',
        'rule_distance_blur': 'Distances are computed from the shifted coordinates, so they may differ from the true ones by up to {m} m.',
        'rule_redbook': 'Red Data Book species are listed only when verifiers confirmed at least one detection in the period.',
        'lead_effort': '{n} recorders worked in the period, {days} recorder-days and {hours} recording hours in all (Table {{tab:effort}}).',
        'lead_species': 'Species detected: {n}, of them birds {birds}, amphibians {amphibians}, bats {bats} (Table {{tab:species}}).',
        'lead_species_verified': 'Species confirmed by verifiers: {n}, of them birds {birds}, amphibians {amphibians}, bats {bats} (Table {{tab:species}}).',
        'lead_redbook': 'Red Data Book of Ukraine species ({n}): {names} (Table {{tab:redbook}}).',
        'lead_redbook_item': '{name}, locations: {k}',
        'lead_wide': 'Most widespread species by share of locations: {names}.',
        'lead_compare': 'Earlier years are compared in Tables {{tab:cmp_effort}} and {{tab:cmp_species}}.',
        'lead_cols': ['Species', 'Scientific name', 'RDBU', 'Loca-tions', 'Share of locations, %', 'Between neighbouring locations, km: min / mean / max', 'Largest distance, km'],
        'species_rate_cols': ['Det.', 'Det. days', 'Per 100 rec.-days', 'Conf.'],
        'redbook_rate_cols': ['Det. days', 'Conf.', 'First', 'Last'],
        'undefined': 'not defined',
        'network': 'For reference: all {n} recorder locations stand {lo} / {mean} / {hi} km from the nearest one (smallest / mean / largest), the two farthest apart are {largest} km from each other. Read the distances between locations of a species together with these: they cannot be smaller than the layout of the network allows.',
        'cmp_intro': 'The same calendar window of every year is compared: {span}. For all years the numbers are automatic detections at or above the threshold (common {thr}, some species have their own) plus those confirmed by verifiers, without the rejected ones.',
        'cmp_auto': 'Automatic detections were not checked one by one.',
        'cmp_auto_verified': 'The list holds only species confirmed by verifiers in at least one of the years, but their yearly numbers come from automatic detections that were not checked one by one: how much was verified differs between years more than nature does. The numbers here are therefore larger than in the rest of the report.',
        'cmp_mixed': 'Caution: the years were processed with different classifier versions ({list}). Part of the difference between years may come from that and not from nature. Species concerned: {n}.',
        'cmp_not_analysed': 'Not every year was processed with every classifier: {list}. For species that only such a classifier finds, these years show a dash: the species was not looked for, which is not the same as not found.',
        'cmp_not_analysed_item': '{year}: without {names}',
        'rule_classifiers': 'Classifiers used on the recordings of the period: {names}.',
        'rule_no_frognet': 'FrogNET was not run on these recordings, so the absence of amphibians from the report means nothing.',
        'cmp_effort_table': 'Effort by year',
        'cmp_effort_cols': ['Period', 'Recorders', 'Of them ≥ 10 days', 'Rec.-days', 'Hours', 'Locations shared with the report period', 'To the nearest location, km: min / mean / max'],
        'cmp_effort_note': '* low effort: fewer than 5 recorders that worked at least 10 days, or less than a quarter of the recorder-days of the best year. Such years do not support conclusions. Dash: no monitoring.',
        'cmp_species_table': 'Species by year: share of locations, % / detection days per 100 recorder-days',
        'cmp_change': 'Report period against {base}',
        'cmp_species_note': 'Dash for a year: no monitoring, or the species was not looked for; dash for a share: too few recorders. † fewer detections than the minimum ({n}). "Within error": the 95 % intervals of the two rates overlap. "Higher" and "lower" are about the detection rate, not about the number of animals. Red Data Book species are listed when verifiers confirmed them in at least one of the compared years.',
        'cmp_years_cut': 'The table shows the last {n} years; earlier ones are used in the lists of new and undetected species.',
        'verdict': {'higher': 'higher', 'lower': 'lower', 'within': 'within error'},
        'verdict_none': 'not enough data',
        'cmp_dist_table': 'Locations with the species by year: number; mean distance to the nearest one / largest, km',
        'cmp_dist_note': 'Red Data Book of Ukraine species and the {n} most frequent species.',
        'cmp_new': 'Detected this year for the first time in the compared years ({n}): {names}.',
        'cmp_missing': 'Detected earlier but not this year ({n}): {names}.',
        'cmp_lists_note': 'Whether a species is on a list depends on effort and on where the recorders stood, so a list alone does not mean that a species has arrived or disappeared.',
        'cmp_no_new': 'No species was detected for the first time in the compared years.',
        'cmp_no_missing': 'Every species of the earlier years was detected this year too.',
        'cmp_chart': 'Detection days per 100 recorder-days by year; the band is the 95 % interval (bootstrap over recorders), hollow circles mark low-effort years',
        'cmp_absent': {'no_data': 'No comparison with earlier years: there are no recordings from the same window of earlier years.',
                       'too_long': 'No comparison with earlier years: the selected period is longer than a year.'},
        'h_phenology': 'Arrival and vocal activity',
        'phen_intro': 'Start: the first day of sustained vocal activity, when at least 3 days out of 7 had 3 or more detections of the species over all recorders together. Single early detections do not make a date. Dates come from automatic detections that were not checked one by one.',
        'phen_marks': 'Marks. "≤": not later than, because half as many recorders or fewer worked before this date, so the species may have been there earlier; "≥": not earlier than, because half as many recorders worked after it. "?": doubtful (long before the main activity of the species, or a species whose automatic identifications are often wrong). "(c)": a detection confirmed by verifiers within 14 days of the date.',
        'arrivals_table': 'Arrival dates by song and time of vocal activity',
        'arrivals_note': 'Only species that regularly come for the summer and are not heard here in December and January. Dash: no sustained activity, no recordings, or a first activity that does not look like an arrival (heard before the period began, or first after 31 May). The last day is the end of song, not departure.',
        'arrivals_none': 'No arrival dates can be given for this period: summer visitors either had no sustained vocal activity or were already singing when the period began.',
        'activity_table': 'Vocal activity of other species in the report period',
        'activity_cols': ['Species', 'Start', 'Most active week', 'End', 'Days with detections'],
        'arrival_cols': ['Most active week', 'Last day'],
        'activity_note': 'Red Data Book of Ukraine species, amphibians and the most frequent of the rest. Most active week: most detections per recorder-day. Red Data Book species without sustained activity are not in the table.',
        'phen_before': 'before the period', 'phen_after': 'and after the period', 'phen_confirmed': '(c)',
        'phen_not_found': 'No species had sustained vocal activity in the period.',
        'rule_own_threshold': '{n} species have a score threshold of their own, at which at least 95 % of identifications are right judging by the checked recordings (but not below {floor}): {names}. The common threshold {thr} applies to the rest.',
        'rule_unreliable': '‡ most automatic identifications of the species at this score were wrong in the checked recordings of the platform (confirmed of checked): {names}. The presence of these species needs confirming by ear.',
        'sp_where': '{name}: locations {k} of {n}{share}, detection days {days} ({rate} per 100 recorder-days), of them confirmed {confirmed}.',
        'sp_where_verified': '{name}: locations {k} of {n}{share}, confirmed detection days {days} ({rate} per 100 recorder-days).',
        'sp_share': ' (share {share} %)',
        'sp_season': 'Detected most often in: {months}.',
        'sp_hours': 'Most detections per recording hour were at {hour}:00–{next}:00.',
        'sp_arrival': 'Arrival by song: {date}.',
        'sp_change': 'Compared with {base}, the detection rate{auto} is {verdict} ({now} against {before} per 100 recorder-days).',
        'sp_within': 'The difference in detection rate{auto} from {base} is within error ({now} against {before} per 100 recorder-days).',
        'sp_auto': ' (automatic detections in both years)',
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
    out = {sid for sid in present if sid in data.species and n_detections.get(sid, 0) < min_detections}
    if min_detections <= MIN_DETECTIONS_LOW or not out:
        return data, 0
    return replace(data, species={s: v for s, v in data.species.items() if s not in out}), len(out)


def classifiers_used(conn, inst_condition, inst_params, start, end):
    """'BirdNET 2.4', 'FrogNET 3' … with any detection in the period, at any score."""
    return [r[0] for r in conn.execute(text(f"""
        SELECT DISTINCT c.name || ' ' || c.model_version FROM classifiers c
        WHERE EXISTS (SELECT 1 FROM recordings r JOIN locations l ON l.location_id = r.location_id
                      JOIN detections d ON d.recording_id = r.recording_id
                      WHERE d.classifier_id = c.classifier_id AND {inst_condition}
                        AND (r.datetime_start AT TIME ZONE :tz)::date BETWEEN :d0 AND :d1)
        ORDER BY 1
    """), dict(inst_params, tz=ga.LOCAL_TZ, d0=start, d1=end)).fetchall()]


def drop_unconfirmed_redbook(data, meta):
    """(view without Red Data Book species nobody confirmed, how many were left out)."""
    confirmed = {sid for per in data.confirmed.values() for sid, days in per.items() if days}
    present = {sid for per in data.detections.values() for sid, days in per.items() if days}
    out = {sid for sid in present if meta.get(sid, {}).get('redbook') and sid not in confirmed}
    return replace(data, species={s: v for s, v in data.species.items() if s not in out}), len(out)


def unconfirmed_summary(data, meta):
    """Species with detection days in ``data`` and none confirmed, most days first.
    Bats are left out: nobody can confirm ultrasound by ear on the verification page."""
    confirmed = {sid for per in data.confirmed.values() for sid, days in per.items() if days}
    out = []
    for sid in sorted(set(data.species) - confirmed):
        per = [days[sid] for days in data.detections.values() if days.get(sid)]
        if per and meta.get(sid, {}).get('class') != 'Mammalia':
            info = data.species[sid]
            out.append({'id': sid, 'name_uk': info['name_uk'], 'name_en': info['name_en'],
                        'latin': info['scientific'], 'redbook': meta.get(sid, {}).get('redbook'),
                        'days': sum(len(d) for d in per), 'n_locations': len(per)})
    return sorted(out, key=lambda r: (-r['days'], r['latin']))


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
            verified_only=False, min_detections=MIN_DETECTIONS_LOW, exact_coords=True,
            compare=False, compare_from=None, today=None):
    """Everything the report prints, as plain Python structures.

    ``exact_coords`` is False for a person who does not manage the institution:
    the report then prints the shifted points (coord_privacy.py).
    ``compare`` adds the same window of earlier years, from ``compare_from`` on.
    """
    cond, params = _inst_condition(institution_id)
    # Own thresholds were measured on the reference score only.
    own = rt.load(conn) if score_sql == 'd.confidence' else {}
    score_filter_sql, own_params = rt.filter_sql(own, score_sql, score_filter_sql)
    species_params = dict(species_params or {}, **own_params)
    raw = ga.fetch_gap_data(conn, cond, params, start_date=start, end_date=end, taxon='all',
                            species_condition=species_condition, species_params=species_params,
                            score_sql=score_sql, score_filter_sql=score_filter_sql)
    data = verified_view(raw) if verified_only else ga.apply_threshold(raw, threshold, own)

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

    data, n_unconfirmed = drop_unconfirmed_redbook(data, meta)
    data, n_below = drop_rare(data, n_detections, min_detections)
    report = summarize(data, meta, diel, n_detections)
    report['verified_only'] = bool(verified_only)
    report['exact_coords'] = bool(exact_coords)
    report['facts'].update(min_detections=min_detections, n_below_min=n_below)
    if not verified_only:
        report['facts']['n_redbook_unconfirmed'] = n_unconfirmed
    report['classifiers'] = classifiers_used(conn, cond, params, start, end)
    report['threshold'] = threshold
    report['own_thresholds'] = own
    report['checked'] = rt.checked(conn, threshold, own)
    unreliable = {sid for sid, counts in report['checked'].items() if rt.unreliable(counts)}
    if compare:
        windows, reason = rc.windows_for(conn, cond, params, start, end, today or date.today(),
                                         compare_from)
        report['compare_absent'] = reason
        if windows:
            fetched = rc.fetch(conn, windows, cond, params, threshold, species_condition,
                               species_params, score_filter_sql)
            report['compare'] = rc.build(windows, fetched, data.locations, min_detections, verified_only)
    pool = {r['id']: r for r in (report['compare']['species'] if report.get('compare') else [])}
    pool.update({r['id']: r for r in report['species']})
    for row in pool.values():
        row['unreliable'] = row['id'] in unreliable
    for row in (report['compare']['species'] if report.get('compare') else ()):
        row['unreliable'] = row['id'] in unreliable
    windows = (report['compare']['years'] if report.get('compare')
               else [{'start': start, 'end': end, 'label': rm.window_label(start, end)}])
    daily, recorders = rp.fetch(conn, windows, cond, params, threshold, species_condition,
                                species_params, score_filter_sql)
    report['phenology'] = rp.build(windows, daily, recorders, list(pool.values()), unreliable)
    report['phenology']['species'] = list(pool.values())
    # For the to-do file: species that wait for a listener, also in a verified report.
    report['unconfirmed'] = unconfirmed_summary(ga.apply_threshold(raw, threshold, own), meta)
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
            if rm.is_present(len(days), len(days & data.confirmed.get(lid, {}).get(sid, set()))):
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

    effort_days = {lid: len(days) for lid, days in data.effort_days.items()}
    species_rows = []
    for sid, n in records.items():
        points = [(data.locations[lid]['lat'], data.locations[lid]['lon']) for lid in sorted(locations_of[sid])
                  if data.locations[lid].get('precise', True)]
        info = data.species[sid]
        m = meta.get(sid, {})
        hourly = diel.get(sid, [0] * 24)
        species_rows.append({
            'id': sid, 'name_uk': info['name_uk'], 'name_en': info['name_en'],
            'latin': info['scientific'], 'category': m.get('class') or 'other',
            'class': m.get('class'), 'order': m.get('order'), 'family': m.get('family'),
            'redbook': m.get('redbook'), 'records': n, 'confirmed': confirmed[sid],
            'n_locations': len(locations_of[sid]),
            'share': rm.share(locations_of[sid], effort_days)[0],
            'distances': rm.distances(points),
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
        'network': rm.distances([(r['lat'], r['lon']) for r in loc_rows if r['precise']]),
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


def marked_label(row, lang):
    """Name for a table; ‡ on species whose automatic detections are mostly wrong."""
    return species_label(row, lang) + ('‡' if row.get('unreliable') else '')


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

def _num(value, lang, digits=1):
    """Number with the decimal separator of the report language."""
    out = f'{value:.{digits}f}'
    return out if lang == 'en' else out.replace('.', ',')


def _share(value, lang):
    return '–' if value is None else _num(100.0 * value, lang, 0)


def _nearest(dist, lang, t):
    """'min / mean / max' distance between neighbouring locations."""
    if not dist:
        return t['undefined']
    return ' / '.join(_num(dist[k], lang) for k in ('min', 'mean', 'max'))


def _lead_cells(row, lang, t):
    """The columns every species table starts with, the same in the camera-trap report."""
    dist = row['distances']
    return (marked_label(row, lang), row['latin'],
            REDBOOK_LABELS[lang].get(row['redbook'], row['redbook']) if row['redbook'] else '',
            row['n_locations'], _share(row['share'], lang), _nearest(dist, lang, t),
            _num(dist['largest'], lang) if dist else '–')


def _grouped(species, t, make_row, ncols):
    """Rows in systematic order under class headings: (rows, group rows, red rows)."""
    rows, groups, reds = [], [], []
    cats = CLASS_ORDER + tuple(sorted({r['category'] for r in species} - set(CLASS_ORDER)))
    for cat in cats:
        group = sorted((r for r in species if r['category'] == cat), key=rk.systematic_key)
        if not group:
            continue
        groups.append(len(rows))
        rows.append((t['cat'].get(cat, cat),) + ('',) * (ncols - 1))
        for r in group:
            if r['redbook']:
                reds.append(len(rows))
            rows.append(make_row(r))
    return rows, groups, reds


def _day_label(d, start, end):
    """Day inside the period; the year only when the period has two."""
    return d.strftime('%d.%m' if start.year == end.year else '%d.%m.%y')


def index_chart(compare, rows, lang, t):
    """Small multiples: rate by year with its interval, gaps where nobody listened."""
    years = compare['years']
    cols, nrows = 2, (len(rows) + 1) // 2
    fig = rk.new_figure(6.7, 1.9 * nrows + 0.3)
    x = list(range(len(years)))
    nan = float('nan')
    for i, row in enumerate(rows):
        ax = fig.add_subplot(nrows, cols, i + 1)
        cells = [row['cells'].get(k) for k in x]
        rate = [c['rate'] if c else nan for c in cells]
        low = [c['low'] if c and c['low'] is not None else nan for c in cells]
        high = [c['high'] if c and c['high'] is not None else nan for c in cells]
        ax.fill_between(x, low, high, color='#b2dfdb', linewidth=0, zorder=1)
        # A lone year between gaps has no band to fill, so the interval is drawn too.
        for k in x:
            if low[k] == low[k]:
                ax.plot([k, k], [low[k], high[k]], color='#4db6ac', linewidth=1, zorder=2)
        ax.plot(x, rate, color='#00695c', linewidth=1.4, zorder=3)
        for k in x:
            if rate[k] == rate[k]:
                ax.plot([k], [rate[k]], marker='o', markersize=4.5, color='#00695c', zorder=4,
                        markerfacecolor='white' if years[k]['low'] else '#00695c')
        ax.set_title(species_label(row, lang), fontsize=8)
        ax.set_xticks(x)
        ax.set_xticklabels([y['label'] for y in years], fontsize=7)
        ax.set_xlim(-0.4, len(years) - 0.6)
        ax.set_ylim(bottom=0)
        ax.tick_params(labelsize=7)
        for side in ('top', 'right'):
            ax.spines[side].set_visible(False)
        if i % cols == 0:
            ax.set_ylabel(t['rate_axis'], fontsize=7)
    fig.tight_layout()
    return rk.figure_png(fig)


def _year_cell(cell, lang):
    if cell is None:
        return '–'
    if not cell['n']:
        return '0'
    mark = '†' if cell['below_min'] else ''
    return f"{_share(cell['share'], lang)} / {_fmt_rate(cell['rate'], lang)}{mark}"


def _distance_cell(cell, lang):
    if cell is None:
        return '–'
    if not cell['distances']:
        return str(cell['n_locations'])
    d = cell['distances']
    return f"{cell['n_locations']}; {_num(d['mean'], lang)} / {_num(d['largest'], lang)}"


def _write_compare(w, report, lang, t, threshold, min_detections):
    """Section «Порівняння з минулими роками»."""
    cmp_ = report['compare']
    years, species = cmp_['years'], cmp_['species']
    last = len(years) - 1
    now = years[last]
    w.heading(t['h_compare'], level=2)
    fmt = '%d.%m' if now['start'].year == now['end'].year else '%d.%m.%Y'
    span = f"{now['start'].strftime(fmt)}–{now['end'].strftime(fmt)}"
    w.para(t['cmp_intro'].format(span=span, thr=_num(threshold, lang, 2)) + ' '
           + t['cmp_auto_verified' if report.get('verified_only') else 'cmp_auto'])
    if cmp_['mixed']:
        w.para(t['cmp_mixed'].format(n=cmp_['n_mixed'], list='; '.join(
            f"{release}: {', '.join(labels)}" for release, labels in cmp_['mixed'].items())), bold=True)

    if cmp_['not_analysed']:
        w.para(t['cmp_not_analysed'].format(list='; '.join(
            t['cmp_not_analysed_item'].format(year=year, names=', '.join(names))
            for year, names in cmp_['not_analysed'].items())))

    def head(y):
        return y['label'] + ('*' if y['low'] else '')
    w.table(t['cmp_effort_table'], t['cmp_effort_cols'], [
        (head(y), y['n_recorders'], y['n_eligible'], y['recorder_days'], f"{y['hours']:.0f}",
         y['common'], _nearest(y['distances'], lang, t)) if y['has_effort']
        else (head(y),) + ('–',) * 6 for y in years
    ], col_widths_cm=[2.0, 2.0, 2.0, 2.0, 2.0, 3.0, 4.0], font_size=10, key='cmp_effort', center_cols=range(1, 7),
        note=t['cmp_effort_note'])
    if not species:
        w.para(t['no_records'])
        return

    shown = list(range(max(0, len(years) - MAX_TABLE_YEARS), len(years)))
    base = cmp_['base']
    header = [t['lead_cols'][0]] + [head(years[i]) for i in shown]
    if base is not None:
        header.append(t['cmp_change'].format(base=years[base]['label']))

    def species_row(r):
        cells = [_year_cell(r['cells'].get(i), lang) for i in shown]
        if base is not None:
            cells.append(t['verdict'].get(r['change'], t['verdict_none']))
        return (marked_label(r, lang), *cells)
    rows, groups, reds = _grouped(species, t, species_row, len(header))
    n_side = len(shown)
    verdict_w = [3.0] if base is not None else []
    note = t['cmp_species_note'].format(n=min_detections)
    if len(shown) < len(years):
        note = t['cmp_years_cut'].format(n=len(shown)) + ' ' + note
    w.table(t['cmp_species_table'], header, rows, col_widths_cm=[4.2] + [(12.8 - sum(verdict_w)) / n_side] * n_side + verdict_w,
            font_size=10, key='cmp_species', center_cols=range(1, len(header)), note=note, group_rows=groups, red_rows=reds, name_cols=(0,))

    def total(r):
        return (r['cells'].get(last) or {'n': 0})['n']
    frequent = sorted(species, key=lambda r: (-(r['cells'][last]['rate'] or 0) if last in r['cells'] else 0,
                                              r['latin']))
    main = redbook_first(frequent, COMPARE_SPECIES)
    rows, groups, reds = _grouped(main, t, lambda r: (species_label(r, lang), *(
        _distance_cell(r['cells'].get(i), lang) for i in shown)), len(shown) + 1)
    w.table(t['cmp_dist_table'], [t['lead_cols'][0]] + [head(years[i]) for i in shown], rows,
            col_widths_cm=[4.4] + [12.6 / len(shown)] * len(shown), font_size=10, key='cmp_distance',
            center_cols=range(1, len(shown) + 1),
            note=t['cmp_dist_note'].format(n=sum(1 for r in main if not r['redbook'])),
            group_rows=groups, red_rows=reds, name_cols=(0,))

    def names(items):
        return ', '.join(species_label(r, lang) for r in sorted(items, key=rk.systematic_key))
    w.para(t['cmp_new'].format(n=len(cmp_['new']), names=names(cmp_['new'])) if cmp_['new']
           else t['cmp_no_new'])
    w.para(t['cmp_missing'].format(n=len(cmp_['missing']), names=names(cmp_['missing']))
           if cmp_['missing'] else t['cmp_no_missing'])
    w.para(t['cmp_lists_note'])
    charted = [r for r in main if total(r) or r['redbook']]
    for rows in _chunks(charted, SEASON_SPECIES):
        w.figure(index_chart(cmp_, rows, lang, t), t['cmp_chart'])


def _date_text(event, side, lang, t, year=True):
    """'≤ 12.04.2026?', the marks of one end of the activity."""
    if side == 'start' and event['before']:
        return t['phen_before']
    if side == 'end' and event['after']:
        return t['phen_after']
    out = event[side].strftime('%d.%m.%Y' if year else '%d.%m')
    if event[f'{side}_bound']:
        out = ('≤ ' if side == 'start' else '≥ ') + out
    if side == 'start':
        out += '?' if event['doubtful'] else ' ' + t['phen_confirmed'] if event['confirmed'] else ''
    return out


def _week_text(peak):
    return f"{peak[0].strftime('%d.%m')}–{peak[1].strftime('%d.%m')}" if peak else '–'


def _write_phenology(w, report, lang, t):
    """Section «Приліт і голосова активність»."""
    phen = report['phenology']
    years, last = phen['years'], len(phen['years']) - 1
    by_id = {r['id']: r for r in phen['species']}
    w.heading(t['h_phenology'], level=2)
    if not phen['activity'] and not phen['arrivals']:
        w.para(t['phen_not_found'])
        return
    w.para(t['phen_intro'])
    w.para(t['phen_marks'])
    shown = list(range(max(0, len(years) - MAX_TABLE_YEARS), len(years)))
    listed = [by_id[sid] for sid, dated in phen['arrivals'].items() if any(dated.get(i) for i in shown)]
    if listed:
        def row(r):
            dated, now = phen['arrivals'][r['id']], phen['activity'].get(r['id'])
            return (marked_label(r, lang),
                    *(_date_text(dated[i], 'start', lang, t, year=False) if dated.get(i) else '–' for i in shown),
                    _week_text(now['peak']) if now else '–',
                    _date_text(now, 'end', lang, t, year=False) if now else '–')
        header = [t['lead_cols'][0]] + [years[i] for i in shown] + t['arrival_cols']
        rows, groups, reds = _grouped(listed, t, row, len(header))
        w.table(t['arrivals_table'], header, rows,
                col_widths_cm=[4.0] + [7.6 / len(shown)] * len(shown) + [2.9, 2.5], font_size=10,
                key='arrivals', center_cols=range(1, len(header)), note=t['arrivals_note'],
                group_rows=groups, red_rows=reds, name_cols=(0,))
    else:
        w.para(t['arrivals_none'])
    dated_ids = {r['id'] for r in listed}
    rest = [r for r in phen['species'] if r['id'] in phen['activity'] and r['id'] not in dated_ids]
    rest.sort(key=lambda r: (-phen['activity'][r['id']]['n_days'], r['latin']))
    always = [r for r in rest if r['redbook'] or r['category'] == 'Amphibia']
    picked = always + [r for r in rest if r not in always][:max(0, ACTIVITY_SPECIES - len(always))]
    if picked:
        def activity_row(r):
            e = phen['activity'][r['id']]
            return (marked_label(r, lang), _date_text(e, 'start', lang, t, year=False), _week_text(e['peak']),
                    _date_text(e, 'end', lang, t, year=False), e['n_days'])
        rows, groups, reds = _grouped(picked, t, activity_row, 5)
        w.table(t['activity_table'], t['activity_cols'], rows, col_widths_cm=[4.6, 3.4, 3.3, 3.4, 2.3],
                font_size=10, key='activity', center_cols=range(1, 5), note=t['activity_note'],
                group_rows=groups, red_rows=reds, name_cols=(0,))


def species_text(row, report, lang, t):
    """A few sentences on one species, only from the numbers of the report."""
    out = [t['sp_where_verified' if report.get('verified_only') else 'sp_where'].format(
        name=species_label(row, lang), k=row['n_locations'], n=report['facts']['n_locations'],
        share='' if row['share'] is None else t['sp_share'].format(share=_share(row['share'], lang)),
        days=row['records'], rate=_fmt_rate(row['rate'], lang), confirmed=row['confirmed'])]
    effort = report['effort_month']
    # Months with a quarter of the best month's effort: a rate over three days is noise.
    need = PEAK_EFFORT_SHARE * max(effort.values(), default=0)
    rates = {k: n / effort[k] for k, n in row['by_month'].items() if effort.get(k) and effort[k] >= need}
    if row['records'] >= TEXT_MIN_DAYS and rates:
        top = sorted(sorted(rates, key=lambda k: -rates[k])[:3])
        multi = len({y for y, _m in effort}) > 1
        out.append(t['sp_season'].format(months=', '.join(
            MONTHS_FULL[lang][m - 1] + (f' {y}' if multi else '') for y, m in top)))
    if sum(row['diel']) >= TEXT_MIN_DAYS:
        hour = max(range(24), key=lambda h: row['diel_rate'][h])
        out.append(t['sp_hours'].format(hour=hour, next=(hour + 1) % 24))
    phen = report.get('phenology')
    if phen:
        event = phen['arrivals'].get(row['id'], {}).get(len(phen['years']) - 1)
        if event:
            out.append(t['sp_arrival'].format(date=_date_text(event, 'start', lang, t)))
    compare = report.get('compare')
    if compare:
        same = next((r for r in compare['species'] if r['id'] == row['id']), None)
        if same and same['change']:
            now, before = same['cells'][len(compare['years']) - 1], same['cells'][compare['base']]
            out.append(t['sp_within' if same['change'] == 'within' else 'sp_change'].format(
                auto=t['sp_auto'] if report.get('verified_only') else '',
                base=compare['years'][compare['base']]['label'], verdict=t['verdict'][same['change']],
                now=_fmt_rate(now['rate'], lang), before=_fmt_rate(before['rate'], lang)))
    return ' '.join(out)


def _write_lead(w, report, facts, lang, t, verified):
    """A few sentences with the main numbers; the tables hold the rest."""
    species = report['species']
    w.para(t['lead_effort'].format(n=facts['n_locations'], days=facts['recorder_days'], hours=facts['hours']))
    if species:
        w.para(t['lead_species_verified' if verified else 'lead_species'].format(
            n=facts['n_species'], birds=facts['n_birds'], amphibians=facts['n_amphibians'],
            bats=facts['n_bats']))
        red = sorted((r for r in species if r['redbook']), key=rk.systematic_key)
        if red:
            w.para(t['lead_redbook'].format(n=len(red), names='; '.join(
                t['lead_redbook_item'].format(name=species_label(r, lang), k=r['n_locations'])
                for r in red)))
        wide = sorted((r for r in species if r['share']), key=lambda r: (-r['share'], -r['records']))[:5]
        if wide:
            w.para(t['lead_wide'].format(names=', '.join(
                f"{species_label(r, lang)} ({_share(r['share'], lang)}\u00a0%)" for r in wide)))
    if report.get('compare') and report['compare']['species']:
        w.para(t['lead_compare'].format())


def write_docx(report, path, *, lang, institution_name, start, end, boundary=None,
               boundary_name=None, tiles=None, progress=None, threshold=ga.DEFAULT_THRESHOLD):
    """Write the DOCX for a computed ``report`` (output of ``collect``).

    Everything after the title page sits under one Heading 1, so the report can
    be pasted next to another one and Word renumbers both (REPORT_FORMAT.md).
    """
    verified = bool(report.get('verified_only'))
    compare = report.get('compare')
    lang = 'en' if lang == 'en' else 'uk'
    t = T[lang]
    progress = progress or (lambda *a, **k: None)
    w = rk.DocxWriter(table_word=t['table_word'], figure_word=t['figure_word'])
    _names_for(w, report['species'] + (compare['species'] if compare else []))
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
    if compare:
        subtitle.append(t['mode_compare'].format(first=compare['years'][0]['label'],
                                                 last=compare['years'][-1]['label']))
    else:
        subtitle.append(t['mode_single'])
    subtitle.append(t['generated'].format(date=date.today().strftime('%d.%m.%Y')))
    w.title(t['title'], subtitle, own_page=True)

    w.heading(t['h_main'])
    if not verified:
        w.para(t['unverified_warn'], bold=True)
    species = report['species']
    w.heading(t['h_summary'], level=2)
    _write_lead(w, report, facts, lang, t, verified)
    w.table(t['h_summary'], None, fact_rows, col_widths_cm=[11, 4])
    if inside is not None and points and inside < len(points):
        w.para(t['outside_note'].format(n=len(points) - inside, total=len(points)))
    w.heading(t['h_rules'], level=3)
    rules = [r.format(thr=_num(threshold, lang, 2)) for r in t['rules_verified' if verified else 'rules']]
    if not verified:
        rules.append(t['rule_redbook'])
    every = list({r['id']: r for r in (compare['species'] if compare else []) + species}.values())
    every.sort(key=rk.systematic_key)
    own = report.get('own_thresholds') or {}
    # In a verified report automatic scores matter only for years and dates.
    owned = [r for r in every if r['id'] in own]
    if owned:
        rules.append(t['rule_own_threshold'].format(
            n=len(owned), floor=_num(rt.OWN_MIN, lang, 2), thr=_num(threshold, lang, 2),
            names=', '.join(f"{species_label(r, lang)} ({_num(own[r['id']], lang, 2)})" for r in owned)))
    doubted = [r for r in every if r.get('unreliable')]
    if doubted:
        rules.append(t['rule_unreliable'].format(names='; '.join(
            f"{species_label(r, lang)} ({report['checked'][r['id']][0]}/{report['checked'][r['id']][1]})"
            for r in doubted)))
    if facts.get('min_detections', MIN_DETECTIONS_LOW) > MIN_DETECTIONS_LOW:
        rules.append(t['rule_min'].format(n=facts['min_detections']))
    used = report.get('classifiers')
    if used:
        rules.append(t['rule_classifiers'].format(names=', '.join(used)) + (
            '' if any(c.startswith('FrogNET') for c in used) else ' ' + t['rule_no_frognet']))
    rules += [t['rule_present'], t['rule_share'], t['rule_distance']]
    if not report.get('exact_coords', True):
        rules.append(t['rule_blur'].format(m=coord_privacy.BLUR_DISTANCE_M))
        # Each end of a distance is shifted, so the error is up to twice as large.
        rules.append(t['rule_distance_blur'].format(m=2 * coord_privacy.BLUR_DISTANCE_M))
    w.bullets(rules)
    progress(30)

    extent = rk.map_extent(boundary, points, aspect=MAP_ASPECT)

    w.heading(t['h_effort'], level=2)
    if _mapped(report):
        w.figure(effort_map(report, extent, tiles, boundary, t), t['effort_map'])
    progress(40)
    w.table(t['effort_table'], t['effort_cols'], [
        (r['name'], _coord_cell(r, 'lat'), _coord_cell(r, 'lon'), _fmt_date(r['first']), _fmt_date(r['last']),
         r['recorder_days'], f"{r['hours']:.0f}", r['records'], r['n_species'])
        for r in report['locations']
    ], col_widths_cm=[3.6, 1.6, 1.6, 1.9, 1.9, 1.5, 1.4, 1.6, 1.1], font_size=9, key='effort')
    months = month_keys(start, end)
    multi = len({y for y, _m in months}) > 1
    w.figure(bar_chart([month_label(k, lang, multi) for k in months],
                       [report['effort_month'].get(k, 0) for k in months],
                       t['effort_axis'], horizontal=False, height=2.6), t['effort_month'])

    w.heading(t['h_redbook'], level=2)
    red = [r for r in species if r['redbook']]
    if not red:
        w.para(t['redbook_none'])
    else:
        w.table(t['redbook_table'], t['lead_cols'] + t['redbook_rate_cols'], [
            (*_lead_cells(r, lang, t), r['records'], r['confirmed'] or '',
             _day_label(r['first'], start, end), _day_label(r['last'], start, end))
            for r in sorted(red, key=rk.systematic_key)
        ], col_widths_cm=[2.15, 2.1, 1.7, 1.35, 1.35, 2.0, 1.6, 1.15, 1.0, 1.25, 1.35], font_size=9,
            note=t['confirmed_note'], red_rows=range(len(red)), name_cols=(0, 1), key='redbook')

    w.heading(t['h_species'], level=2)
    if not species:
        w.para(t['no_records_verified' if verified else 'no_records'])
    else:
        header = t['lead_cols'] + t['species_rate_cols']
        rows, groups, reds = _grouped(species, t, lambda r: (
            *_lead_cells(r, lang, t), '' if r['detections'] is None else r['detections'],
            r['records'], _fmt_rate(r['rate'], lang), r['confirmed'] or ''), len(header))
        w.table(t['species_table'], header, rows,
                col_widths_cm=[2.2, 2.2, 1.7, 1.35, 1.35, 2.0, 1.6, 1.25, 1.2, 1.15, 1.0], font_size=9,
                note=t['confirmed_note'], group_rows=groups, red_rows=reds, name_cols=(0, 1), key='species')
        top = species[:TOP_CHART_SPECIES]
        w.figure(bar_chart([species_label(r, lang) for r in top], [r['records'] for r in top],
                           t['records_axis']), t['top_chart'])
    progress(50)

    if species:
        w.heading(t['h_distribution'], level=2)
        if report.get('network'):
            net = report['network']
            w.para(t['network'].format(n=net['n'], lo=_num(net['min'], lang), mean=_num(net['mean'], lang),
                                       hi=_num(net['max'], lang), largest=_num(net['largest'], lang)))
        top_maps = species[:MAX_SPECIES_MAPS]
        mapped = red + [r for r in top_maps if not r['redbook']]
        w.para(t['maps_intro'].format(n=len(top_maps)))
        for i, row in enumerate(mapped):
            w.para(species_text(row, report, lang, t))
            w.figure(species_map(report, row, extent, tiles, boundary, t),
                     t['species_map'].format(name=species_label(row, lang), latin=row['latin']))
            progress(50 + 35 * (i + 1) / len(mapped))

        w.heading(t['h_activity'], level=2)
        for rows in _chunks(redbook_first(species, SEASON_SPECIES), SEASON_SPECIES):
            w.figure(season_chart(report, rows, months, lang, t), t['season_chart'])
        diel_rows = redbook_first([r for r in species if sum(r['diel'])], DIEL_SPECIES)
        for rows in _chunks(diel_rows, DIEL_SPECIES):
            w.figure(diel_chart(rows, lang, t), t['diel_chart'])

    if compare:
        _write_compare(w, report, lang, t, threshold, facts.get('min_detections', MIN_DETECTIONS_LOW))
    elif report.get('compare_absent'):
        w.heading(t['h_compare'], level=2)
        w.para(t['cmp_absent'][report['compare_absent']])
    if report.get('phenology'):
        _write_phenology(w, report, lang, t)
    progress(95)
    w.save(path)
    return path
