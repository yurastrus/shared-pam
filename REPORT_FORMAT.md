# Report format: Chronicle of Nature (Літопис природи) style

Target for the DOCX built by `/<lang>/camera-traps/report` and `/<lang>/pam/report`:
the output should drop into Section 5 «Тваринний світ» of a reserve's or national
park's annual Chronicle of Nature volume with no reformatting.

A copy of this file lives in each submodule (`shared-ct`, `shared-pam`); the copies
are independent like the rest of the report code.

## Sources and what each one actually governs

| Source | Governs | Does NOT govern |
|---|---|---|
| Програма Літопису природи, наказ Мінекоресурсів і НАН України 25.11.2002 № 465/430 (ed. T. L. Andrienko, Akademperiodyka 2002, 103 pp.) | Section list and numbering (5 = fauna, 6 = protected species), content of each subsection, model tables, species-list language, Red List table columns, abundance notation | Fonts, margins, caption layout. The Programme says nothing about typography. |
| Roztochya Nature Reserve volumes 2020–2025, Section 5 (`G:\My Drive\2 - Заповідник Розточчя\2 - Літописи природи\1 - Літописи ПЗ Розточчя`) and the `litopys-generator` that reproduces them | Typography, caption wording and placement, author line, Latin-name style, Red Book colouring | Other institutions' house style (may differ in detail) |
| ДСТУ 3008:2015 | Only as a fallback where neither of the above says anything | Not the target: a Chronicle volume is not a research report under ДСТУ 3008 (no abstract, no title-page form) |

The Programme was read from the original DOC files in
`2 - Зразки літописів інших установ та методичні матеріали.zip → Інструкції по літописах.7z`
(the online copies at zakon.rada / ligazakon / dtkt are rate-limited or paywalled
and cut off before Section 5).

## Requirements from the Programme (content)

- **Section 5 structure** (fixed numbering):
  - 5.1 Інвентаризація фауни. Species lists in Ukrainian **and** Latin, "following
    the latest classification systems" (i.e. systematic order: class → order →
    family → species, not alphabetical, not by count). Table 10 model: per order,
    number of species recorded over the whole period / this year / of which new.
  - 5.2 Чисельність фонових видів тварин: 5.2.1 ссавці, 5.2.2 птахи,
    5.2.3 плазуни та земноводні, 5.2.4 риби, 5.2.5 наземні безхребетні.
    Every abundance figure comes with its effort unit (model tables give
    «ос./1 км», «ос./100 к.-д.»), so camera-trap indices are «реєстрацій на
    100 пасткодіб», acoustic ones per recorder-day / recording hour.
  - 5.3 Екологічний моніторинг фонових і рідкісних видів: at least the 10 most
    characteristic species and all rare species, yearly: spatial distribution by
    habitat, phenology, reproduction.
- **Section 6** (protected species), Table 31 model columns: group; species
  Latin **with author**; Ukrainian name; Red Data Book of Ukraine category;
  regional red list; Bern appendix; Bonn appendix; CITES appendix; European Red List.
  Table 32: residence status (ос./розмн./зим./міг.), abundance (number with
  i/p/f/m, or class 1-5, 6-10, 11-50 …, or C/R/V/P), trend (задов./зменш./збільш./спорад.).
- Camera traps and acoustic monitoring are not mentioned (2002 text). Methods
  therefore need their own short paragraph: what was counted, the counting rule
  (one record = species × location × day), effort, verification rule.
- Each volume is approved by the institution's director; the original stays at
  the institution, copies go to the ministry by 1 May. The approval page belongs
  to the whole volume, not to a section, so the generator does not produce one.

## Requirements from the volumes (presentation)

| Item | Chronicle style | Current biomon report |
|---|---|---|
| Page | A4, margins left 3 cm, right 1 cm, top 2 cm, bottom 2 cm | 2 cm all round |
| Body font | Times New Roman 14 pt, line spacing 1.5, first-line indent 1.25 cm, justified | Calibri 11, single, left |
| Table text | Times New Roman 11 pt (12 acceptable) | 9 pt |
| Headings | `5.2.1. Чисельність ссавців` numbered, bold; level 1 in capitals (`5. ТВАРИННИЙ СВІТ`) | `1. Загальні відомості`, Word default blue headings |
| Author line | Centred line of surnames with initials directly under the subsection heading (`Струс Ю.М., Струс В.О.`) | none |
| Table caption | `Таблиця 5.N` on its own line, right-aligned; title on the next line, centred; both above the table | `Таблиця N. title` bold, one line, left |
| Figure caption | `Рис. 5.N. Text.` below the figure, centred | `Рис. N.` (no section prefix) |
| Numbering | Through the section with a section prefix (`5.1, 5.2 …`); prose refers to numbers («табл. 5.3») | plain `1, 2 …` |
| Species names | Ukrainian name, then Latin in parentheses in italics: `козуля (Capreolus capreolus)`; in tables Latin italic | Latin not italic |
| Red Book species | Red font in text and tables (not in figures); category in a column | category column only |
| Notes under tables | `*`, `**` footnotes, justified, body size | italic 8 pt |
| Title page | None at section level (belongs to the volume) | Title + subtitle block |

## Decisions (2026-12-03)

- Species order: **systematic** (class → order → family → species), as the
  Programme requires. Number of records stays as a column.
- The title block («Звіт фотопасткового моніторингу», institution, period) **stays**
  at the top. It is not part of the Chronicle style; it is kept for use of the
  report outside the volume.

- **Own numbering, done by Word, not by text.** The output is a report, not a
  finished Chronicle section, so it keeps its own sections (1. Загальні відомості
  … 7. Добова активність) and plain table/figure numbers (Таблиця 1, Рис. 1).
  Whoever pastes it into a volume renumbers it there, and Word does that:
  - headings: a multilevel list (`1.`, `1.1.`, `1.1.1.`) bound to Heading 1-3;
    the heading text has no number in it;
  - captions: `SEQ Таблиця` / `SEQ Рисунок` fields (`SEQ Table` / `SEQ Figure`
    in English), the same fields as Word's Insert Caption. The current number is
    stored as the field result; after moving things, select all and press F9.
- Decimal comma in the Ukrainian report (`0,07`); coordinates keep the dot.

## Common layout with the camera-trap report (2026-12-31)

The two reports stay separate but have to merge in Word: paste one after the
other, delete the title pages, Ctrl+A, F9.

- The title block (institution, period, mode) is alone on the first page.
- Everything else sits under one Heading 1 («Акустичний моніторинг» here,
  «Фотопастковий моніторинг» there); sections are Heading 2, in this order: main
  facts, effort and data quality, Red Data Book species, species list,
  distribution, activity, comparison with earlier years, then the section only
  this method has (here: arrival and vocal activity).
- References to tables are `REF` fields to bookmarks: write `{tab:key}` in a text
  and give the table `key=...`. Bookmarks here start with `pam_`, there with
  `ct_`, so they do not collide.
- Species and Red Data Book tables start with the same seven columns: species,
  Latin name, RDBU category, locations, share of locations (%), nearest-neighbour
  distance min / mean / max (km), largest distance (km). Then the rates of the
  method, always with their unit. No row number column.
- Distances: great-circle, 0.1 km, without imprecise locations
  (`coord_quality.py`); one location is «не визначається»; a reader who sees
  shifted coordinates gets distances between the shifted points.
- What to improve goes into a separate to-do file, never into the report.
- The report states facts to compare with a management plan. It never says that a
  goal is met, gives no overall index and no trend test on short series.

## Figures (2026-12-31)

One look for the camera-trap and the acoustic report. All drawing is in
`report_figures.py`, an **identical copy** in both submodules (they never import
each other); `tests/test_report_figures.py` in biomon fails when the copies differ.
Change one, copy it over the other.

- **Black and grey; red only for the circles on maps** (`MARKER`, opaque, with a white halo; prints as dark
  grey). Grey circles were lost among the ponds and the boundary (owner, 2026-12-31). The reports are mostly printed in black and white (owner's
  request). Dark = species, middle grey = work of the devices, light grey = earlier years.
  Hatching = devices not working (not zero), hollow mark = little effort or nothing recorded,
  whiskers = 95% interval. Red Book species stay red in text and tables, where the category
  is also written in a column.
- **Printed size.** Figures are drawn at the size they have on A4, 300 dpi, PNG (greyscale, maps with a palette),
  letters 7-8.5 pt. Liberation Sans is bundled in `fonts/` (OFL), so the server and a
  developer's machine give the same picture.
- **One panel per species**, all panels of one size, six panels to a figure, two figures to a page.
- **Maps** follow the Roztochya Chronicle generator: light grey roads, rivers, ponds and villages
  on white, the boundary as the heaviest line; legend, scale and north arrow in a strip below.
  Circle area is proportional to the number. Locations closer in print than the smallest
  circle are merged and their values added. A village name that the boundary would cross is dropped.
  Species maps are 13 cm wide, two to a page, even with two-line captions.
- **Background source:** OpenStreetMap vectors from the public Overpass service, cached on disk for
  a year. The request holds only the map frame rounded outwards to 0.02 degrees, never a device
  location. No answer = grey map tiles; no tiles = plain white with boundary and points.

Species texts come first, each pointing to its map; the maps follow, two to a page.

## Implementation

`report_kit.DocxWriter` (each submodule): styles, heading list, SEQ captions,
`set_names()` for Latin italics and red Red Data Book names, `systematic_key()`
for table order. Charts and maps still choose species by number of records.
Tests: `tests/test_ct_report.py` (Chronicle layout section), `tests/test_pam_report.py`.
