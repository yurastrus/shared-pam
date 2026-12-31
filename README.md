# shared-pam

Passive Acoustic Monitoring (PAM) module for the [biomon](https://github.com/yurastrus/biomon) platform. It ingests automated BirdNET classifier output, manages a human-verification workflow for audio segments, calculates per-species accuracy metrics, and produces long-term abundance trends (RAI) and biotope-activity summaries.

The package is a Flask blueprint (`pam_bp`) consumed as a Git submodule by biomon at `app/pam/`.

---

## Database schema

The PAM module uses its own PostgreSQL database (`pam_db`, configured via `PAM_DATABASE_URL`). Tables are managed with raw SQL migrations; the five analytics tables are additionally declared as SQLAlchemy ORM models in `pam_analytics_calculator.py`.

### Core detection pipeline

| Table | Key columns | Purpose |
|---|---|---|
| `species` | `species_id`, `scientific_name`, `common_name_en`, `common_name_uk`, `required_role` | Species catalogue; `required_role` gates access per species |
| `locations` | `location_id`, `name`, `latitude`, `longitude` | Acoustic monitoring stations |
| `recordings` | `recording_id`, `filename`, `location_id`, `datetime_start`, `duration_minutes` | One row per audio file processed by BirdNET |
| `detections` | `detection_id`, `recording_id`, `species_id`, `start_s`, `end_s`, `confidence`, `conf_perch_v2`, `classifier_id`, … | One row per biological event `(recording_id, species_id, start_s, end_s)`, with **one score column per classifier**. `confidence` is the current BirdNET (or FrogNET) score and `classifier_id` the release that gave it, see "Classifier versions". A NULL means that model did not report the event |
| `models` | `model_id`, `name`, `version`, `program`, `conf_column` | Classifier-model catalogue. `conf_column` names the `detections` column holding that model's score and is the **only** source of the model → column mapping. `conf_column IS NULL` disables a model: it is neither offered for import nor shown in the dashboard switcher (this is how Nocmig / Nocmig V2 Beta are turned off) |

> **Why the scores are inline** (migration 0006). They used to live in a
> `detection_models(detection_id, model_id, confidence)` link table, where a
> 4-byte score cost ~84 bytes of storage: a 23-byte tuple header, an 8-byte
> `detection_id`, and a primary-key entry. On production that table held
> 1979 MB for 378 MB of numbers, of which 24,728,562 of 24,772,161 rows were a
> byte-identical copy of `detections.confidence`.
>
> The decisive reason is not size, though. Dashboards filter on "one species,
> score above a threshold", and a composite index `(species_id, <score>)` can
> only cover that while both columns live in the same table. With the score in a
> separate table the filter is split across two tables, which no index can
> cover — measured 90 ms → 610…1452 ms per dashboard query, unchanged by
> `random_page_cost` tuning or by rewriting the join as `EXISTS`.
>
> Adding a classifier is `ALTER TABLE detections ADD COLUMN conf_<model> real`
> (metadata-only and instant in PostgreSQL 11+) plus a `models.conf_column`
> value. Prefer adding the column only once that model has data: `detections`
> has 7 columns, and the 9th widens the NULL bitmap from 1 byte to 2, making
> every new row 8 bytes larger.

### Classifier versions (migration 0022, 2026-12-25)

BirdNET releases change; the site reads one column. `detections.confidence` is the **current** score,
`detections.classifier_id` → `classifiers (name, model_version, analyzer_version)` says whose it is, and
`detection_score_history` keeps the scores it replaced. All writes go through `classifier_versions.py`:

- a **newer** release that finds the same detection (recording, species, seconds) replaces score and label;
  the row stays, so do its segments and votes. New finds are added. What it did not find is left alone.
- an **older** release never replaces a newer score. Versions compare as numbers (3.10 > 3.9).
- recordings are the same when the name without extension is the same (`uq_recordings_stem`), so `.flac`
  results meet `.wav` recordings.
- BirdNET 3.0 renamed 20 of our species; `data/birdnet_3_renamed_species.csv` brings them back to our names.
- the release comes from the CSV columns `model`, `analyzer_version` (written by the owner's GPU program),
  else from the choice on the import page (`BirdNET 3.0`, analyzer 3.0.0, by default since 2026-12-31;
  files made by 2.4 need 2.4 chosen). `PAMImportProcessor` itself still defaults to 2.4.
- a new release needs no DDL and no code: its row in `classifiers` is added by the first import.
- `segments.classifier_id`: whose score `confidence_level` is. The accuracy metrics still pool the releases
  of `model_id` 1; filter by it before comparing thresholds of 2.4 and 3.0.

Existing data: 1 = BirdNET 2.4 / analyzer before 3.0, 2 = the server's first runs (2.4 / 3.0.0),
4 = FrogNET 3 imported before, analyzer not recorded. Set up with `scripts.init_pam_classifier_versions`.

> Import supports two formats (see `pam_import_utils.py`): **BirdNET CSV** (species resolved by scientific name) and **Raven Selection Table** (`.txt` from BirdNET Analyzer / Chirpity; species resolved by English common name, using the per-recording **File Offset** for `start_s`). Schema migrations live in [`migrations/`](migrations/).

### Verification pipeline

| Table | Key columns | Purpose |
|---|---|---|
| `segments` | `id`, `species_id`, `filename`, `confidence_level`, `location_name`, `recorded_date`, `recorded_time`, `file_path`, `upload_date`, `status`, `recording_id`, `detection_id`, `model_id`, `selection_method` | Audio clips extracted for human review; `status` tracks lifecycle (`pending` → `completed` → `archived`); `model_id` is the classifier the clip was sampled from and `confidence_level` holds that model's own score (legacy rows backfilled to the BirdNET 2.4 reference) |
| `segment_verifications` | `segment_id`, `user_id`, `verification_result`, `verified_at` | One row per verifier per segment; `verification_result` is 1 (positive) or 0 (negative) |
| `detection_verification_map` | `detection_id`, `segment_id`, `result` | Links verified segments back to raw detections; `result` stores the consensus outcome |
| `evaluation` | `species_id`, `model_id`, `precision_score`, `precision_lower_ci`, `precision_upper_ci`, `total_samples`, `logistic_beta0`, `logistic_beta1`, `logistic_r_squared`, `logistic_n_samples`, `logistic_status`, `p0_9_threshold`, `p0_95_threshold`, `p0_99_threshold` (+ CI columns), `calculation_version`, `calculated_by_user_id`, `logistic_calculated_at`, `is_current` | Accuracy metrics **per (species, model)**; the current row is unique per `(species_id, model_id)` (only `is_current = TRUE` is used). Recalculation computes every model that has verified segments; the results page has a model switcher, defaulting to the BirdNET 2.4 reference |

### Organisation & access

| Table | Key columns | Purpose |
|---|---|---|
| `location_institutions` | `location_id`, `institution_id` | Controls which institutions can see which locations |
| `biotopes` | `biotope_id`, `name` | Biotope type definitions |
| `location_biotopes` | `location_id`, `biotope_id` | Biotope assignment per location |

### Analytics (SQLAlchemy ORM)

| Table | Key columns | Purpose |
|---|---|---|
| `analytics_log` | `species_id`, `detection_count`, `last_calculated_at` | Tracks when each species' analytics were last recalculated |
| `species_monitoring_periods` | `species_id`, `start_month`, `end_month` | Phenological window; restricts trend calculations to the active season |
| `analysis_intermediate` | `species_id`, `location_id`, `year`, `month`, `month_part`, `day_part`, `detection_count`, `effort_hours` | Intermediate aggregates used to compute RAI trends |
| `species_yearly_trends` | `species_id`, `year`, `institution_id`, `mean_rai`, `lower_ci`, `upper_ci`, `calculated_at` | Relative Abundance Index per species / year / institution with 95 % bootstrap CI; unique on `(species_id, year, institution_id)` |
| `species_biotope_yearly_activity` | `species_id`, `biotope_id`, `year`, `institution_id`, `detection_count`, `effort_hours` | Detection density per biotope and year; unique on `(species_id, biotope_id, year, institution_id)` |

Apply `migrations/0010_analytics_checkpoint.sql` in pam_db before enabling the
scheduled analytics job. `python -m app.pam.analytics_job` builds the baseline
on its first successful run and then skips unchanged inputs. Species-specific
changes rebuild those species. Shared changes to recordings or location
assignments rebuild all affected species. The admin button and the CLI flag
`--force` request a full recalculation and save a new baseline on success.

The CLI job (not the admin button) first refreshes the BirdNET accuracy metrics
(`evaluation`) of every (species, model) pair voted on since its last calculation
(`recalculate_all_metrics(only_new_votes=True)`, one verification per segment is
enough, as on the admin page). The analytics then uses the new p0.95 thresholds.
Rows written by the job have `calculated_by_user_id` NULL. If the metrics fail, the
analytics still runs with the old thresholds and the job exits with code 1.

---

## Flask routes

All page routes are prefixed with `/<lang_code>` (e.g. `/en` or `/uk`). API routes follow the same prefix convention.

### Landing & dashboards

| Method | URL | Auth | Description |
|---|---|---|---|
| GET | `/<lang>/pam` | viewer | PAM hub: links to Analytics, Verification, Management |
| GET | `/<lang>/pam/pam_detailed` | viewer | Species dashboard — scatter plots, bar charts, coverage calendar |
| GET | `/<lang>/pam/pam_overview` | viewer | Ranked species overview table |
| GET | `/<lang>/pam-static/<path>` | — | Serves PAM-specific static files (CSS, JS) |

### Audio segment verification

| Method | URL | Auth | Description |
|---|---|---|---|
| GET | `/<lang>/pam/verification/upload` | manager | ZIP archive upload page |
| POST | `/<lang>/pam/verification/upload/process` | manager | Processes uploaded ZIP; extracts segments, runs auto-linking |
| GET | `/<lang>/pam/verification/segments` | pam_verifier | Paginated segment list with status filters |
| GET | `/<lang>/pam/verification/verify` | pam_verifier | Inline audio player + spectrogram verification interface |
| GET | `/<lang>/audio/segments/<id>` | pam_verifier | Streams the audio of a segment the user may verify (else 404) |
| GET | `/<lang>/audio/spectrograms/<id>` | pam_verifier | Spectrogram PNG of a segment the user may verify; generated on first request |
| GET | `/<lang>/audio/spectrograms/<id>/view` | pam_verifier | Custom view (bands, colours, cleaning), rendered in memory, never stored |
| GET / POST | `/<lang>/api/pam/spectrogram-presets` | pam_verifier | Band presets: global + own; save personal (admin also global) |
| DELETE | `/<lang>/api/pam/spectrogram-presets/<id>` | pam_verifier | Delete own personal preset (admin: also global) |
| GET / PUT | `/<lang>/api/pam/spectrogram-settings` | pam_verifier | The user's saved spectrogram view and theme |
| POST | `/<lang>/api/pam/segment-comment` | pam_verifier | Save the user's comment on a segment without an answer (skip) |
| GET | `/<lang>/pam/admin/segment-comments` | admin | All verifier comments with filters |

### Evaluation

| Method | URL | Auth | Description |
|---|---|---|---|
| GET | `/<lang>/pam/evaluation/results` | viewer | BirdNET accuracy results page (precision, logistic curves) |
| GET | `/<lang>/api/evaluation/detailed-results` | viewer | Paginated detailed results with sorting |
| POST | `/<lang>/admin/evaluation/recalculate` | admin | Triggers full or single-species metrics recalculation |
| POST | `/<lang>/admin/verification/cleanup` | admin | Deletes audio/spectrogram files of all `completed` unflagged segments at once and marks them `archived` |

### Data APIs (charts & tables)

| Method | URL | Description |
|---|---|---|
| GET | `/<lang>/api/pam/get-plot-data` | Detection points for scatter plot |
| GET | `/<lang>/api/pam/get-barchart-data` | Daily detection counts |
| GET | `/<lang>/api/pam/get-time-scatter-data` | Time-of-day activity with sunrise/sunset overlay |
| GET | `/<lang>/api/pam/get-species-summary` | Total detections, unique locations, active days |
| GET | `/<lang>/api/pam/get-unique-points` | Detection locations with counts (for maps) |
| GET | `/<lang>/api/pam/get-species-ranking` | Species ranked by detection count |
| GET | `/<lang>/api/pam/get-overview-stats` | Platform-wide totals (detections, species, locations) |
| GET | `/<lang>/api/pam/get-locations-map` | Location polygons + detection counts for the map layer |
| GET | `/<lang>/api/pam/get-filters-data` | Cascading filter options (institution → location → biotope) |

### Verification APIs

| Method | URL | Auth | Description |
|---|---|---|---|
| GET | `/<lang>/api/verification/segments` | authenticated | Paginated segment list with per-segment stats |
| GET | `/<lang>/api/verification/next-segment` | pam_verifier | Returns the next unverified segment for the current user |
| GET | `/<lang>/api/verification/filter-options` | pam_verifier | Options of every filter on the verification page under the other selections |
| POST | `/<lang>/api/verification/submit` | pam_verifier | Saves a verification result |
| GET | `/<lang>/api/verification/stats` | authenticated | User's verification totals and per-species breakdown |
| GET | `/<lang>/api/verification/consensus-status` | authenticated | Consensus statistics and top-verifier leaderboard |

---

The verification page's filters travel as `class_name`, `order_name`, `family_name`, `species_id`,
`institution_ids` and `filter_location_ids` (since 2026-12-26, comma-separated, any of the locations).
The location list follows the institution and the taxa; picked locations narrow the taxa and species but
never the institution list, and choosing another institution clears them. `location_ids` is a different
parameter: the fixed scope of a link from a map, matched through the detection, with no control on the page.

### The 3 s window of a longer clip (2026-12-26)

The verifier answers for the 3 s the classifier judged, but clips cut on the server are 9 s:
3 s before the detection, the detection, 3 s after (`audio_cut.clip_window`; until 2026-12-26 the clip began with it). By default the page
plays only that window (yellow lines); the ↔ tick plays the whole clip and is cleared with every segment. Clips no
longer than the window have no tick. The position is `segments.window_start_s` (migration 0024, second of the clip,
NULL = 0: the clip starts with the detection). The manual cutter sends it, because its shift moves the window.
Anything that cuts clips starting elsewhere must store it.

`_segment_access_sql` is one `EXISTS ... location_id IN (public or own)`: written as "public OR own" with two EXISTS,
Postgres reads all recordings twice (0.8 s against 0.26 s per query).

## Translations / i18n

The module ships an autonomous Babel domain — `pam` — independent of the host application's `messages` domain.

| Item | Value |
|---|---|
| Domain name | `pam` |
| Catalog files | `translations/<locale>/LC_MESSAGES/pam.po/.mo` |
| Extraction config | `babel.cfg` (covers this directory only) |
| Runtime lookup | `domain.py` — `flask_babel.Domain`; falls back to the host `messages` domain when a string is not found |

The blueprint's `__init__.py` injects `_` / `gettext` / `ngettext` into every template via a context processor, so templates use the standard `{{ _('…') }}` syntax without changes.

To update translations (run from the **biomon repo root**):

```bash
# 1. Extract  (no -D here: pybabel extract has no such option, the domain is
#              set on update/compile)
venv/Scripts/pybabel extract -F app/pam/babel.cfg -k _l -k lazy_gettext -o app/pam/messages.pot .

# 2. Merge
venv/Scripts/pybabel update -i app/pam/messages.pot -d app/pam/translations -D pam

# 3. Translate new msgstr in translations/en/LC_MESSAGES/pam.po and remove #, fuzzy markers.
#    The uk catalog needs no changes (msgids are already in Ukrainian).
#    Read every fuzzy msgstr before clearing the flag: pybabel guesses from the
#    nearest existing msgid, and the guesses can be plain wrong (it once
#    rendered "Квітень" as "Wind" from a weather column). Step 4 uses -f, so a
#    fuzzy guess left in place ships to users.

# 4. Compile (-f required)
venv/Scripts/pybabel compile -f -d app/pam/translations -D pam
```

Replace `venv/Scripts/` with `venv/bin/` on Linux.

---

## Biotope auto-assignment from landcover

Admin hub (`GET /<lang>/pam/admin`, admin-only) with a background action that
assigns biotopes to monitoring points from ESA WorldCover (10 m) via Google Earth
Engine — the PAM counterpart of camera_traps' feature. For each point it samples
the landcover histogram in a radius (default 100 m), takes the top-N classes
(default 3), maps them to biotopes via `biotope_landcover_map`, and **adds** the
missing ones (`ON CONFLICT DO NOTHING` on `location_biotopes` — existing biotopes
are never removed).

- **Module:** `biotope_autoassign.py` — self-contained (does NOT import app.sdm /
  app.camera_traps). Lazy `import ee`, own GEE init from `GEE_SERVICE_ACCOUNT_KEY`,
  `frequencyHistogram` over `Point.buffer(radius)`, additive assignment, background
  `threading.Thread`. `gee_landcover_available()` gates the button; the run is
  wrapped so any failure is recorded, never crashing the site (503 when GEE is off).
- **Routes:** `POST /<lang>/pam/admin/biotopes/auto-assign` (202/409/503),
  `GET .../status` (polling). Template: `pam_admin.html`.
- **Supporting tables** (created idempotently by `ensure_schema()` — no committed
  init script; the DDL lives in the module docstring and self-heals on first use):
  - `biotope_landcover_map (worldcover_class UNIQUE, biotope_id FK)` — the class →
    biotope mapping, managed **directly in the DB**, not in the UI.
  - `pam_calculation_log (source_name UNIQUE, status, started_at, …)` — a generic
    keyed status log for background jobs (polled by the admin page).
- **Seeding (pam_db, one-off):** PAM already has a rich biotope set, so only the
  general biotopes with no good existing match are added — **`Ліс` / `Forest`**
  (class 10), **`Оголений ґрунт` / `Bare / sparse vegetation`** (class 60, i.e.
  bare/sand/desert, not cliffs), and **`Водно-болотне угіддя` / `Wetland`**
  (class 90, broader than reeds). The other classes map to existing biotopes
  (20→Кущі, 30→Лука, 40→C/г поля, 50→Населені пункти, 80→Озера та водосховища).
  Snow/mangroves/moss omitted as irrelevant for Ukraine. Bulk assignment is
  triggered by the admin button, not automatically.

---

## Simultaneous detections (co-occurrence), Beta since 2026-09-10

A lower bound on the number of individuals calling at the same time, from data
already in `pam_db`. If one species is detected at N sufficiently separated
locations inside one short time window, at least N individuals were calling in
that window. **Admin-only for now**, both the page and the hub card: the output
is easy to over-read as an abundance estimate.

Ported from the `Одночасні детекції` CLI prototype (desktop), with matplotlib
figures replaced by Plotly plots and a Leaflet web map.

### What it is not

Not an abundance estimate. It says nothing about silent individuals, and it is
not effort-normalised: a window in which only three recorders were running
cannot produce a high count.

### Files

| File | Role |
| --- | --- |
| `cooccurrence.py` | the whole numeric core: window SQL, projection, spacing rule, width sweep. Flask-free apart from taking an open SQLAlchemy connection, so it is unit-testable without an app context |
| `templates/pam_cooccurrence.html` | the page: filter panel, KPI tiles, histogram, two-mode Leaflet map, sweep panels |
| `routes.py` | `GET /<lang>/pam/cooccurrence`, plus `GET .../filters`, `POST .../run`, `POST .../sweep`, `GET .../export` under `/api/pam/cooccurrence/`. Admins have full access. PAM managers are limited to locations linked to institutions they manage. |

### Nothing computes on page load

Opening the page runs only the cheap lookups (species list, period bounds, and
the `/api/pam/cooccurrence/filters` cascade). The analysis starts on
**Розрахувати**; the width sweep is a second button, because it costs more and
is not always wanted. Same shape as the other PAM analytics pages.

### Filters

Species and period, plus five narrowing controls:

* **Ecoregion** ("Розточчя", "Мале Полісся", "Карпати", …). Since 2026-12-16 a
  column of the location (`locations.ecoregion_code`, see "Location ecoregions"
  below): `_cooc_ecoregions` lists the regions of the managed locations and
  `_cooc_institution_ids` turns the pick into a `ScopeSelection`. Ecoregion and
  institution are a **union**, not an intersection. The biotope/location
  cascade sends the region to `/filters`, which narrows the same way.
* **Institution / biotope / location** — the cascade is scoped to the same
  institutions as the analysis.
* **Season window**, picked in **decades** (ten-day thirds of a month), which
  is the unit field seasons are named in: "April, first decade" to "May, second
  decade" rather than two bare dates. `season_decades()` builds the 36 rows;
  the "from" list offers the first day of each decade and the "to" list the
  last, so that example resolves to 1 April … 20 May. A third decade runs to
  the end of its month, and February's takes 29, so the window covers
  29 February in leap years and matches nothing on that day in ordinary ones.

  The season window **narrows the date range, it does not replace it**: the
  clause is an extra AND inside the period, so both filters keep their full
  effect. Measured on the dev data: whole record 6 692 detections → 3 248 for
  1 Apr–20 May across all years → 3 177 when the period is additionally cut to
  2025 → 0 when it is cut to 2024.

  The comparison is `month * 100 + day`, **not** day-of-year, because
  day-of-year shifts by one after 29 February and would silently move the
  window in leap years. A window that wraps the new year (1 Dec to 15 Feb) is
  the union of two ranges, and `season_clause` writes that case out
  separately.

### Human verification is visible, not hidden

A detection a person confirmed is a different kind of evidence from a
classifier score, so it is on the surface. The window query joins
`detection_verification_map` (keyed on the authoritative
`segments.detection_id`; no filename or datetime heuristics) and
`segments.positive_verifications`, and `verification_level` grades each
(window, location):

| Level | Meaning | Map colour |
| --- | --- | --- |
| 2 | consensus on a detection, or two or more positive votes | green ramp |
| 1 | exactly one positive vote | green ramp |
| 0 | nobody has listened | blue `#2c7fb8` |
| -1 | people listened and rejected it | red `#b30000` |

The green is a **ramp, not two fixed shades**: the shade carries how many
people confirmed the point, scaled to `max_positive_votes` for the whole run
rather than per window, so a shade means the same thing while flipping between
windows and the darkest green in view really is the best-verified point in the
selection. Five ColorBrewer Greens stops, neither extreme (the palest vanishes
on a light basemap, the darkest reads as black). Consensus keeps a darker
outline, so that fact is not lost when the vote count alone gives a pale fill.

Today the whole database tops out at **two** positive votes per segment: two
verifiers reach consensus and the segment stops being served, so the ramp
usually shows two shades. It spreads over more on its own as verification
deepens, with no code change. `verification_level` is still what the ranking
and the CSV use; the ramp is a display of `positive_votes`.

Windows are ordered by `n_verified`, then `max_level`, then `max_votes`, so a
better-verified window leads among equally verified ones.

Red therefore always means "a person said no"; a location suppressed by the
spacing rule is a dashed **grey** circle, not a red one.

The Top-windows table lists only windows reaching `TABLE_MIN_COUNTED` = 2
well-separated locations. A single location carries no simultaneity however
many detections it holds: one bird singing twelve times in a minute is still
one bird, so those rows were noise in a table about co-occurrence. The
histogram, the KPI tiles and the CSV export still cover every window, because
the shape of the whole distribution is what shows how rare the co-occurrences
are, and the export is the audit trail. When nothing in the selection reaches
two, the list falls back to single-location windows and says so rather than
going blank.

Windows carrying a confirmed counted location rank above merely large ones,
because those are the citable ones. The returned slice is the union of the
verification-ranked head and the count-ranked head, so a three-location peak
cannot be pushed off a list full of single-location verified windows, and
`peak_window` stays a property of the bound (max `n_counted`), not of the list
order. The table sorts on every column client-side, so either view is one
click.

**Counting is not changed by any of this.** A rejected detection still occupies
its window; it is only labelled. Dropping consensus-rejected detections from
the bound is a defensible next step and a separate decision.

### The two parameters that decide the answer

* **Minimum distance** handles pseudo-replication. `cluster_method` says how:
  `greedy` (default) enforces the rule *inside each window*, keeping a
  largest-first subset of the detecting locations that is pairwise at least
  `min_distance_m` apart, so no location is discarded a priori and the greedy
  answer stays a lower bound. `complete` builds global clusters of bounded
  diameter. `single` builds global connected components and is offered for
  comparison only: in a dense network it chains, and at 1000 m the Розточчя
  network collapses from 61 locations to 4 clusters.
* **Confidence threshold** handles classifier error. A false positive at two distant
  points in the same minute fabricates a "simultaneous pair". The page takes a
  **raw confidence** on the chosen model column (`detections.confidence` or
  `conf_perch_v2`, whitelisted because the name is interpolated into SQL).
  Default `DEFAULT_MIN_CONF = 0.95`, which leans strict: a false positive at
  two distant points in the same minute fabricates a simultaneous pair.
  Reading the threshold off the species logistic precision fit in `evaluation`,
  the way `/pam/pam_detailed` does, is a deliberate later step.

### How the query works

Detection time is not stored: it is reconstructed as
`recordings.datetime_start + detections.start_s`, then binned with
`date_bin(width, ts, origin)`. All aggregation is server-side, so only the small
(window, location) table travels to Python. Shifting `origin` by less than the
width is what makes overlapping windows possible, at one database pass per
offset (`MAX_DB_PASSES` caps that).

The sweep works differently, because binning in SQL fixes one width per query.
It fetches the raw event times once and scans them in Python, which covers every
width in a single round trip and makes the maximum **exact over all window
positions** rather than only over aligned bins: the maximum is always attained
by a window whose left edge sits on a detection.

### Limits, all enforced server-side

`STATEMENT_TIMEOUT_MS` 30 s per query (`SET LOCAL`, so the pooled connection
goes back unchanged), `MAX_DB_PASSES` 12, `SWEEP_MAX_EVENTS` 20 000 and
`SWEEP_MAX_WIDTHS` 120. The sweep cost is (events × widths) in Python, hence a
limit far below the CLI prototype's 400 000, which was tuned for a script
nobody waits on. Everything runs synchronously; the heaviest observed case is
about ten seconds.

### Map

One Leaflet container, two modes. **Window** draws the whole filtered network as
grey dots, counted locations as filled circles sized by detection count,
locations suppressed by the spacing rule as dashed open circles, and around each
counted point a circle of *half* the minimum spacing, so the rule holds exactly
when no two circles overlap. **Network** (after a sweep) draws every co-detecting
pair as a line coloured and thickened by the smallest window at which that pair
ever co-occurs, with node size showing the number of partners.

### From a point to the verification queue

Each popup on the window map offers one action, chosen by what the point
actually needs:

* **Верифікувати (N)** — for any `pam_verifier`, when the point still has
  segments this person could vote on. Links to
  `/pam/verification/verify?species_id=&location_ids=&from_ts=&to_ts=&scope_label=`.
* **Нарізати саме ці детекції** — shown to admins and PAM managers when nothing is left to
  verify (usually because no segments were ever cut for those detections).
  Links to the targeted cutter, `/pam/verification/segment-window`, with the
  exact window (see below).
* **або вибірка за весь місяць** — the same case, second link: the stratified
  sampler at `/pam/verification/sample-upload`, which can only narrow to
  month + year. Kept because a co-occurrence is often a reason to sample that
  site properly, not just to cut two clips.

`n_verifiable` per (window, location) comes from the window query itself:
segments of those detections that are `pending` and carry no vote from this
user (a skip or an "unknown" counts as a vote and hides the segment). The
predicate is `verifiable_expr()`, and the host's segment access baseline is
**passed in** rather than rebuilt, so the page and the queue cannot drift apart
on who may see what. With no verifier asking, the whole expression collapses to
a literal `0`.

The cutters and their APIs also accept PAM managers. Their location scope is
limited to institutions where they hold PAM management rights. Uploads are
checked against the detection's source recording and location.

Both target pages accept those parameters:

* `/api/verification/next-segment` gained `location_ids`, `from_ts`, `to_ts`,
  applied through `segments.detection_id` → `detections` → `recordings`.
  This has to go through the detection, not the segment:
  `segments.recorded_date/recorded_time` is the **recording's** start, shared by
  every segment cut from that recording, so it cannot tell one minute from
  another. Timestamps are parsed by `_parse_ts_arg`, which tolerates the two
  ways a URL mangles an offset (`+00:00` arriving as a space, and `Z`) and
  answers 400 rather than leaking a database error.
* `pam_verification_interface.html` carries the three values into every request
  of the flow (next-segment, stats, cascade), seeds `class_name` and
  `institution_ids` too, and shows a banner naming the narrowing with a link
  that drops it. Without the banner a verifier cannot tell why the queue is
  three segments long.
* `pam_sample_upload.html` gained `applyPrefill()`. The chain there is
  institution → locations → species (the species list is server-side per
  location), so the prefill awaits each step instead of setting five fields at
  once.

One limit worth knowing: popup actions exist only for points in **listed**
windows, i.e. those with two or more well-separated locations. A verifiable
detection sitting in a single-location window is not reachable this way, by
the same design decision that keeps singles out of the table.

### Targeted cutting: `pam_segment_window.html`

A second, hidden page (`/pam/verification/segment-window`, admin) that cuts
**exactly** the detections of one time window. It exists because the stratified
sampler answers a different question: its finest time unit is month + year, so
a link from one 60-second window offered 99 detections for May at Чорні озера
when the window itself held one.

| | sample-upload | segment-window |
| --- | --- | --- |
| Question | "give me a representative set for measuring precision" | "cut the detections behind this point" |
| Time unit | month + year | an exact `from_ts … to_ts` |
| Selection | confidence-stratified random sample | every match, in time order |
| Filling in | institution → locations → species cascade | nothing: it all arrives in the URL |
| In the hub | yes | **no** — opened cold it would have nothing to work on |

Measured on the same point: whole May 99 detections → one day 15 → one
60-second window 1.

`plan_window_segments()` in `pam_segment_sampling.py` builds the plan.
Two things it must get right:

* The window applies to the **reconstructed** detection time
  (`recordings.datetime_start + detections.start_s`), exactly as the
  co-occurrence page bins it. Filtering `datetime_start` alone would answer
  "which recordings started in the window". `WINDOW_RECORDING_SLACK` equals
  `cooccurrence.RECORDING_SLACK`, and a test pins that: a disagreement would
  offer to cut detections the map never counted.
* Dedup is the sampler's — a detection already cut for **this model** is
  skipped — so a second visit to the same point offers only what is missing,
  and "nothing to cut" is a normal, informative outcome rather than an error.

`MAX_WINDOW_SEGMENTS = 200` caps it: a single window cannot legitimately hold
hundreds of clips worth cutting, and the browser would be asked to decode that
many files.

The browser side is **shared, not copied**: `static/js/segment_cutter.js` holds
the WAV encoder, the header parser, the byte-slice fast path, the decode
fallback, the upload of one clip and the concurrency pool. It was moved out of
`pam_sample_upload.html`, which now calls it too. The module carries no Jinja
(it is a static file, so a `{{ }}` would ship verbatim); each page passes its
own labels and counts its own stats through `onResult`. A test asserts the
sampler template no longer defines `encodeWav` / `cutWavByBytes`, so the two
cannot drift back apart.

### A list of windows in one link (since 2026-11-26)

Both the segment-window cutter and the verification queue accept an optional
`windows` parameter: `LOC@FROM/TO;LOC@FROM/TO;...`, one location per window,
timestamps as `from_ts`/`to_ts` take them (`Z` or an offset). One link then
stands for a whole set of exact windows, e.g. the site-weeks of a study's truth
set, instead of one link per window. Parsing is `_parse_windows_arg()` in
`routes.py` (at most `MAX_WINDOWS` = 300; a malformed item or a reversed window
answers 400).

* **Cutter** (`/api/pam/sample/plan-window` with `windows`): the plan is the
  union of `plan_window_segments()` run per window at its own location,
  de-duplicated by detection and capped at `MAX_LIST_SEGMENTS` = 600; a second
  visit cuts what is left. Locations outside the caller's PAM management are
  skipped, as for a single window.
* **Verification queue**: `_verification_queue_scope()` adds the OR of the
  windows to the detection filter (combined with AND with everything else, so
  it can only narrow); the page carries `windows` into every request and the
  banner counts them.
* Without `windows` nothing changes: every existing deep link (co-occurrence
  map, priorities page, species dashboard) takes the old single-window path.

### Local folders for the sample uploader

The sample uploader and segment-window cutter resolve exact recording filenames through a folder
catalog. On the first run, the browser sends basenames in batches to the PAM
recording-locations endpoint and atomically saves a `location.json` marker in
each folder containing audio. Mixed folders list every resolved location.
Finished leaf folders, including those with zero matches, can be skipped when
resuming an interrupted build. The small root catalog
`.pam-location-folders-v1.json` is saved after the traversal completes.

Subsequent samples look up files directly by name in the folders for their
location IDs. When files are missing, the operator can upload the matches or
search the archive to update the catalog and relevant markers. That search
probes missing filenames directly in marked leaf folders and enumerates
unmarked folders and branches of the tree. Source audio stays on the user's device
until the existing cutter uploads the selected clips. The mode requires a
browser that supports the local directory picker and write access to the
archive. Unchecking the index option uses the regular folder input.

### FLAC archives (since 2026-12-02)

pam_db lists most recordings as `.wav`, while local archives are being
converted to `.flac`. All three cutting paths (sample upload, local export,
segment window) therefore match a recording by its name **without** the audio
extension (`PamSegmentCutter.recordingKey`, `PamRecordingIndex.key`): a plan
naming `X.wav` finds `X.flac` and vice versa. In a picked folder holding both,
the WAV wins (it is cut without decoding). The recording-locations endpoint
looks each name up in every spelling (`.wav/.WAV/.flac/.FLAC`, exact values,
so the filename index is used) and groups by stem. Stems are unique per
location in pam_db (checked 2026-12-02), so dropping the extension is safe.

A clip cut from FLAC is byte-identical to the same clip cut from the WAV:

* FLAC is decoded in an `OfflineAudioContext` at the file's own rate, read from
  STREAMINFO. A normal `AudioContext` resamples to the sound card rate (48 kHz)
  and would change sound and spectrogram. An unreadable FLAC header fails the
  clip instead of falling back to resampling.
* Floats follow Chromium's int16 convention (negative / 0x8000, positive /
  0x7FFF) in both the WAV byte path and `encodeWav`, with rounding, so 16-bit
  sources come back bit for bit. Before 2026-12-02 positive WAV samples lost
  one LSB to truncation. Other browsers' decoders may scale differently; the
  index mode is Chromium-only anyway.
* At most two recordings are decoded at once (`MAX_PARALLEL_DECODES`), since a
  decoded 60-minute file holds about 350 MB.
* The server's WAV→FLAC encoding of uploaded clips is lossless (verified).

`tests/test_pam_flac_cut_identity.py` runs the real cutter in headless Chrome
and pins all of this against the source samples.

### Clip length and species on the sample uploader (since 2026-12-30)

* Clip lengths are 3 and 9 s (`SAMPLE_CLIP_SHIFTS`), 9 s by default with a start
  shift of -3 s: 3 s before the detection, the detection, 3 s after, like the
  server cutter (`audio_cut.clip_window`). Changing the length sets its shift. At
  the start of a recording the clip is still 9 s long here, the server's is shorter.
  The segment-window page keeps its own list (`ALLOWED_SEGMENT_DURATIONS`).
* Species are ticked, up to `MAX_EXPORT_SPECIES` = 20. Ticked ones stand above a
  line and stay there through search, taxonomy filters and location changes; one
  without detections at the chosen locations is greyed out and not requested.
* `/prepare` takes `species_names[]` for both destinations and `sample_size` is the
  limit per species. The `_partN` counter is shared by the species of a server
  plan, because the clip name does not hold the species and equal names are refused
  as duplicates. `/prepare-gaps` takes `species_names[]` too, there the size is the total.

### Local export from the sample uploader (since 2026-11-25)

The sample-upload page has a **destination** switch. "To the server" is the
original page and stays the default; every deep link (species dashboard,
co-occurrence map, verification priorities) lands there. "To a local folder" runs the same filters the other way:
the server plans, the browser finds the recordings through the same folder
index and writes into an output folder the operator picks. Nothing is uploaded.

* **Plan.** `/api/pam/sample/prepare` with `destination: "local"` takes
  `species_names[]` (up to `MAX_EXPORT_SPECIES` = 20, one sampling query
  each), `verification` (`any`, `verified`, `full`, `partial`, `unverified`),
  `verdict` (`any`, `confirmed`, `rejected`) and `unit` (`segments` or
  `files`). `sample_size` becomes the limit per species. The "already cut for
  this model" dedup is off, because an export wants exactly what was verified.
* **Verification state** comes from every segment of the detection, whatever
  its model: `full` = consensus in `detection_verification_map`; `partial` =
  real votes on its segments but no consensus; the verdict is the consensus,
  else the majority of votes (a tie passes only `any`). Shape switches live in
  `build_sampling_query` (`skip_sampled`, `verification`, `verdict`,
  `per_recording`); with their defaults the historical SQL is returned verbatim.
* **Whole files** (`per_recording`): one row per recording, its best-scoring
  detection that passes every filter, stratified by that score. Locked in server
  mode until the server has the disk space.
* **Two steps.** `static/js/local_export.js` first counts per species what would
  be written and how big (exact for files, estimated from WAV headers for
  segments); the copy starts only after a confirm dialog with the totals.
  Files already in the output folder (same name, for whole files also the same
  size) are skipped, so an interrupted export resumes. Copies stream
  (`file.stream().pipeTo`), so large recordings do not fill memory.
* **Layout.** `<output>/<Latin name>/` per species (same folder naming as the
  server ZIP layout) plus a `manifest.csv` per species folder (detection,
  recording, location, time, score, model, verification state, votes, cut
  window), merged across runs. The output folder may not be the archive or lie
  inside it, or the next archive search would index the copies.
* Chromium only (Chrome, Edge): writing needs `showDirectoryPicker`.
* Checks: `tests/test_pam_local_export.py`; UI harness without a database
  `scripts/pam_local_export_ui_harness.py` (port 5083, `/__login`); read-only
  probe on a real DB `venv/Scripts/python -m scripts.probe_pam_export_plan "Bufo bufo"`.

### Export

`GET /api/pam/cooccurrence/export` returns a ZIP with the same two tables the
CLI prototype writes (`__windows_locations.csv`, `__window_summary.csv`) plus a
README of the run parameters. Unlike `/run` it keeps every window, not just the
ones the map shows, so the page and the export can be checked against each
other.

### Next steps

* Drop consensus-rejected detections from the bound, not just label them.
* Threshold from the logistic precision fit (a precision target instead of a raw
  score), and the width-against-precision curves the prototype drew as Figure 5.
* Effort normalisation: divide by the number of locations actually recording in
  each window, derivable from `recordings`.
* A real region filter. `locations.state_province` currently holds one value
  (`Lviv Oblast`), so the institution and location pickers are the only usable
  way to name a region.

---

## Recorder service forecast (manage-locations, since 2026-10-26)

`/<lang>/pam/manage-locations` in "Service" mode colours each recorder by how
long its batteries and SD card will last, and lists them in a **service plan**
table sorted by the date someone should visit. The maths is in
`service_forecast.py` (pure, tested in `tests/test_pam_service_forecast.py`);
`routes.api_get_pam_locations_with_status` only reads the data.

### Statuses
`ok` (>14 days left), `warning` (4-14), `critical` (0-3), `overdue` (the
forecast says it ran out), `stopped` (this deployment's uploaded data end and
the forecast agrees), `removed`, `inactive` (no data and no visit for 200 days),
`no_log` (recordings but no service log), `unknown` (not enough to forecast).

### How the forecast works
* Visits are replayed in order. **Kept batteries / kept card carry over** what
  was left minus what was used since the previous visit; they no longer reset
  the clock (the old code treated "batteries kept" as 200 fresh hours and a kept
  card as empty).
* **Battery capacity is learned from the last year**: a run that stopped
  recording at least 3 days before the next visit, without filling its card,
  gives one sample (days x hours/day). The median per battery type is used once
  there are 3 samples from the last 365 days; otherwise
  `battery_types.estimated_recording_hours`. The window matters because brands
  change under one type: lithium AA (Energizer/Pixel) gave ~450 h until 2025,
  the Varta cells bought in 2026 give ~340 h. On 2026-10-26: NiMH 2500 252 h
  (n=3), lithium AA 339 h (n=12).
* **SD data rate is fixed at 165 MB/h**: every recorder is a Song Meter Micro
  writing 24 kHz 16-bit mono WAV in 5-min files. The old 290 MB/h made 64 GB
  cards look full after 35 days instead of ~60 (at 6 h/day).
* **Fallback capacities are field values** (set by
  `scripts/set_pam_battery_field_hours.py`, previous rated values in its
  header): NiMH 2500 260 h, 2000 210 h, 1900 200 h, lithium AA 340 h. NiMH comes
  from 76 Song Meter runs to cut-off (median 261 h,
  `scripts/analyze_songmeter_battery.py`), lithium from the 2026 service log.
* `is_operational` ("was it working when you arrived") is stored and shown but
  not used: in the log it contradicts the comments too often.

### Service log form
Fields follow the visit purpose: a removal hides batteries, card and schedule
(stored as card "kept" and 0 h, the columns are NOT NULL); an installation
cannot "keep" batteries or a card. A new record is prefilled from the last
visit. Dates more than a day ahead are rejected; hours must be 1-24. Only the
author or an admin can edit or delete a record (`/api/pam/service-visit/<id>/delete`).

### Service plan page (since 2026-11-02)
`/<lang>/pam/service-plan` is the field view of the same forecast: managers
only, locations of institutions they manage (`manage_institution_ids`), admin
all. Map and cards share one selection; KML export and coordinate copy work on
the selection. What is on site now comes from `service_forecast.current_equipment`
(model from the last installation, latest fresh batteries and card).

### Recorder model (since 2026-11-02)
`device_types` (SM Micro 2, SM Micro, SM Mini, SM Mini 2, AudioMoth, Other) and
`service_visits.device_type_id`, set on installation visits only (required
there). Migration `migrations/0009_device_types.sql`; older visits are NULL.

### Performance
One range join over `recordings` for all visits plus one `GROUP BY` for the
latest recording (~0.3 s on 600k recordings), instead of a query per location.
A per-location `LATERAL MAX()` is slow here (~5 s): there is no
`(location_id, datetime_start)` index.

---

## Manager rights per institution (since 2026-10-27)

The `manager` role only opens the manager pages. *Where* someone manages is the
host's per-institution flag (`can_manage_pam` in biomon's `user_institutions`).
Manage-locations, location details/create/update, the service log, coverage and
import ask `access.manage_institution_ids` / `_user_can_edit_pam_location`, not
`allowed_institution_ids` ("can see"). A host without the method falls back to
the old meaning. Segment ZIP upload and evaluation recalculation stay global.

Since 2026-11-13 a holder of the `manager` role sees on manage-locations (map,
service-mode markers, service history) only locations of institutions they
manage, not every location they can see (`_location_page_institution_ids`).
A plain `pam_verifier` keeps the read-only view of what they can see.

---

## Weighted closing rule for verification (since 2026-12-07)

Port of the camera-trap rule (owner's request 2026-12-07). A segment is a
BirdNET clip of ONE species, a vote is yes (1) / no (0) / don't know (2, never
counted), so the rule weighs "yes" against "no" rather than species against
species.

- **Weight** of a vote = `confirmed / (n + k)` for (person, species): n = how
  many times the person voted on that species in segments where the other
  people had a clear head majority, confirmed = how many of those votes matched
  it (`consensus.grade_votes`). k = 10: a record of 10 out of 10 weighs 0.5.
- **Closing:** the historical majority rule (>= 2 yes/no votes, >= 2/3 one
  way) picks the side, and that side must lead the other by >= the threshold
  (1.49) in weighted points. Two newcomers (0.5 + 0.5) wait for a third; two
  experienced people close. Keeping the 2/3 head condition means every reader
  that infers a verdict from `verification_count` / `positive_verifications`
  stays right.
- **BirdNET is not a vote.** Its confidence is why the clip exists, and human
  verdicts are the yardstick for BirdNET's own evaluation (circular otherwise).
  A one-sided "AI says yes" bonus would also block rejections.
- **Closed segments are not recomputed:** a completed / archived segment is
  judged by the 2/3 rule alone, so a correction that keeps the majority never
  reopens it.
- **Authority = the pam_db trigger** `update_segment_stats` (migration 0012),
  which every writer of votes goes through. `consensus.closing_decision` is the
  same rule in Python (estimate, tests); `tests/test_pam_consensus_trigger.py`
  checks they agree on a throwaway PostgreSQL (dev package `pgserver`).
- **Fallback:** while `pam_verifier_weights` is empty, or
  `pam_settings.consensus_mode = 'majority'`, the trigger applies the 2/3 rule
  exactly. A stored threshold / k outside its range is ignored (code default).
- **Weights refresh:** `verifier_weights.refresh` rebuilds the table as a whole
  (advisory lock 72310518); after a vote, at most every 10 min per process, a
  background refresh starts when the newest row is older than 24 h. The first
  fill is deliberate (init script or admin button), because it switches the
  rule on.
- **Admin page** `/<lang>/pam/admin/verifier-weights` (`weights_routes.py`,
  `pam_verifier_weights.html`): accuracy per person (overall, on "yes", on
  "no"), weights per person x species, threshold and k editor with "Estimate",
  "Recheck waiting segments" (re-fires the trigger on pending segments with
  >= 2 yes/no votes). Linked from the PAM admin hub and the verifiers page.
- **Display:** a pending segment with >= 2 votes leaning one way is shown as
  provisional (`single_*`), not as consensus.
- **UI harness without a database:** `scripts/pam_verifier_weights_ui_harness.py`
  (port 5085, `/__login`).

### Deploy

1. `venv/bin/python -m scripts.init_pam_weighted_consensus` (dry run: what the
   rule would change), then `... --apply` (tables + trigger + seeds 1.49 / 10;
   verdicts unchanged because the weights table is still empty).
2. Code: `shared-pam` -> pointer in biomon (myproject has no PAM).
3. Switch on: `... --apply --fill-weights`, or the "Recalculate now" button.
   Revert without code: `INSERT INTO pam_settings (key, value) VALUES
   ('consensus_mode', 'majority')` (or empty the weights table).

Deployed on biomon.app 2026-12-07 in the order code -> migration -> weights,
which is also safe: the new code works without the tables (the page shows
"not created", the vote hook skips), so a pull + immediate HUP never serves
an old worker a template that links a route it lacks.

## Weekly verification reminder (since 2026-12-15)

`app/pam/notifications.py`, the acoustic twin of `app/camera_traps/notifications.py`
(independent copy; the submodules never import each other).

- **Who:** holders of the `pam_verifier` role (not people whose higher role merely
  implies it) with an email, for whom `has_role('pam_verifier')` holds (a role withheld
  until an agreement is signed gets no letter), minus those who opted out
  (`notify_pam_pending` on the host's User, checkbox in the profile).
- **What counts:** `pending` segments the person has not voted on, on locations they may
  see (`routes.segment_access_sql_for(user)`, the rule behind `_segment_access_sql`),
  of species they may see (`species.required_role`). The "remaining" card on the
  verification page ignores `required_role`, so the letter may show fewer.
- Letter from `MIN_PENDING` = 10 segments, split by the person's institutions plus
  public locations (admins: every institution plus locations with none).
- Run by the host: `flask send-pam-reminders [--dry-run] [--only USERNAME]`
  (`--only` skips the role and threshold check, for a test letter).
- Tests: `tests/test_pam_notifications.py` (counting SQL on a throwaway PostgreSQL
  via `pgserver`).

## Segment selection and accuracy metrics (since 2026-12-24)

`segments.selection_method` (migration `0019_segment_selection.sql`) says how a segment
was chosen: `random` (stratified sample, ZIP upload), `priority` ("fill the gaps" button,
later the automatic cutting) or `window` (time-window cutter). NULL = unknown.

- **Only `random` segments enter the accuracy metrics** (`segment_selection.METRICS_ONLY`
  in every query of `pam_evaluation_utils.py`): priority picks are unusual by design.
- Backfill: `scripts.init_pam_segment_selection` (dry run / `--apply`). Before
  2026-11-15 19:37 Kyiv time = random, later = priority (owner's rule).
- `species.audio_season_from` / `audio_season_to` ('MM-DD', both days included, may run over New Year; default the
  whole year): the server drops detections outside the season of the species. Frogs: 02-15 to 06-30.
- `species.audio_min_confidence` (default 0.9): the server-side classifier stores nothing below it. The CSV import
  compares each detection with it too (`PAMImportProcessor(threshold_mode='species')`, the default on the import page
  since 2026-12-31; a new species enters the table with 0.9). The other mode, one `confidence_threshold` for all
  species, is `threshold_mode='single'`, the default of the class. The role floor (0.25, admins 0.1) limits only that
  second mode. Perch scores are on another scale, so by-species import is refused for models that do not write
  `confidence`. The import never applies the season. `species.audio_verify_percent`: see the next section. Both in the species admin form.
- Deploy: migration script, then code, then the script once more.

## Which detections of server audio go to verification (since 2026-12-26)

`segment_rates.py` (rule and formula in its docstring), page `/<lang>/pam/admin/segment-selection` (admin).

- Each detection is kept when a random number is below the threshold of its species, place (points within 25 km) and
  calendar month of recording. Nothing waits for the end of an upload. All such segments are `random`, so the metrics
  may use them; `segments.selection_probability` stores the threshold (NULL = not cut by this rule).
- The budget follows the verifiers: votes of the last 30 days / 2, shared between species so that rare ones get large
  thresholds. Red Book species get 10 times more; a species already verified nearby gets less, down to a fifth.
  Above the budget all thresholds shrink, at twice the budget cutting stops until older segments leave the window.
- The old waiting queue is not counted and not changed.
- **Every coefficient is a setting** (`pam_settings.SEGMENT_RATES`, stored as `auto_segment_<name>`). The page shows
  what new values would change for one location before saving. A new coefficient = a row there, one in `_fields()`
  of `segment_rates_routes.py`, and its use in `segment_rates.py`.
- `species.audio_verify_percent`: empty = automatic, a number = fixed percentage (no limit applies), 0 = never.
- Metrics over segments drawn with different thresholds are unweighted for now; the stored probability allows weighting.
- Deploy: stop the audio worker, `scripts.init_pam_segment_rates` (dry run / `--apply`), code, HUP.
- Tests `tests/test_pam_segment_rates.py`; UI harness `scripts/pam_segment_selection_ui_harness.py` (port 5090).

## Verifier comments on the verification page (since 2026-12-17)

A "Comment" field under the verdict buttons (as wide as the buttons, tooltip on ⓘ):
anything the verifier wants to note, such as other species heard or what the sound was
confused with. Stored in pam_db `pam_segment_comments` (migration `0018_segment_comments.sql`,
`scripts.init_pam_segment_comments`, dry run / `--apply`), one row per (segment, user),
up to 500 characters, deleted with the segment or when the field is emptied.

- Yes / No / Don't know: the page sends `comment` with `/api/verification/submit`, saved in
  the same transaction as the vote (`segment_comments.save_comment`). A request without the
  `comment` key (old cached page) leaves comments alone.
- Skip stores no vote, so the page posts the comment to `/api/pam/segment-comment` (same
  access rule as the segment audio). The next-segment JSON carries `my_comment`, so a skipped
  segment shown again brings the comment back.
- Without the table the field is hidden and answers are saved as before.
- Admins read all comments on `/<lang>/pam/admin/segment-comments` (button with the count on
  the PAM admin page): newest first, 50 per page, filters by author, species and text (literal
  match, `%` and `_` are not wildcards); each card shows the spectrogram, audio, the author's
  own answer ("no answer (skipped)" when there is no vote) and a "Verify" link for pending segments.

The user's answer statistics moved to the left column at the same time: only a colour bar;
all numbers, "remaining" included, open in a popup on hover or focus. The left column blocks
(filters, statistics, segment info) are spaced by one 8 px gap.

## Spectrogram settings on the verification page (since 2026-12-17)

A collapsed panel "Spectrogram settings" under the player on `/pam/verification/verify`.
Nothing changes for a verifier who never opens it: the default view (0 Hz to Nyquist,
magma) is still the cached PNG next to the segment (`utils.generate_spectrogram_image`).

**Pointer read-out:** moving the mouse over any spectrogram (default or custom) shows a small
label with seconds from the segment start and the frequency in Hz. The page maps the pointer
with `PamSpectro.layoutFor` (static/js/spectro_view.js), a mirror of
`spectro_view.vertical_layout`; `test_pam_spectro_view` checks the shared constants and that
the Python layout matches the strips in a rendered PNG. Margins and gaps between strips show
no frequency.

- **Bands:** 1-3 frequency bands with two-handle sliders, drawn as strips one above the
  other (highest upper limit on top) on a shared time axis, as the band-strip
  spectrograms of `pam-utils/listening_sheet/spectro.py` (Eurasian Pygmy Owl paper).
  Slider maximum = Nyquist of the segment (`sample_rate` in the next-segment payload).
- **Presets:** table `pam_spectrogram_presets` in pam_db (migration
  `0015_spectrogram_presets.sql`, `scripts.init_pam_spectrogram_presets`, dry run /
  `--apply`, seeds the two Pygmy Owl presets only while the table is empty;
  on prod the four other first seeds became the owner's personal presets on 2026-12-17). Every
  verifier picks from the list. Since migration `0016_spectrogram_user_presets.sql`
  (same init script) presets have `owner_user_id`: NULL = global (everyone sees, only an
  admin saves or deletes), a user id = personal (any verifier saves up to 30, only the
  owner sees and deletes; others get 404). The admin picks "only for me" / "for everyone"
  next to "Save as preset"; a POST without `scope` from an admin is global (old pages).
  Names are unique among global presets and within one owner.
  Without the table the page offers no presets and saving answers 503.
- **Colours:** magma (default), black on white, white on black, viridis.
- **Remove steady noise (image only):** every frequency row minus its median over time
  (whitening), which flattens wind, streams and hum. **Contrast** moves the colour floor.
- **Cleaned sound:** a band filter (two high-pass and two low-pass biquads) in the
  browser through Web Audio, set to the outer limits of the chosen bands (500 Hz
  high-pass without bands). Audio files are never changed. The audio graph is built
  only on a user gesture, because an `<audio>` routed into a suspended AudioContext is silent.
- **Dark theme:** button next to the loop toggle, `body.dark-theme`, localStorage
  `pam-verify-theme`. All choices and the theme are saved per user in pam_db
  (`pam_spectrogram_user_settings`, one validated JSON row, `PUT /api/pam/spectrogram-settings`
  a second after the last change) and read into the page, so they follow the login between
  browsers. localStorage `pam-spectro-view-v1` stays as the fallback (no table, offline).

Every non-default view is rendered on the fly by `spectro_view.render_view` (scipy STFT,
n_fft 4096, hop 256, matplotlib `Figure` without pyplot) and returned from memory with
`Cache-Control: private, max-age=3600`; a 10 s segment at 24 kHz takes about 0.2 s on the dev machine. The plot keeps
the default image's horizontal geometry (12 % to 98.4 % of the width), which the page's
playback line and click-to-seek rely on; a test checks the pixels. The view route, and
since 2026-12-17 also `/audio/spectrograms/<id>` and `/audio/segments/<id>`, serve a segment
only through `routes.segment_file_for_current_user`: the queue's location access plus the
species' `required_role` checked with `has_role` (role hierarchy: a manager is a verifier).
Anything else is a 404.

Files: `spectro_view.py` (parsing, rendering), `spectro_routes.py` (routes),
`static/js/spectro_view.js` (panel, presets, Web Audio filter, theme), CSS section
"Verification page: spectrogram settings and dark theme". Tests:
`tests/test_pam_spectro_view.py` (presets on pgserver). Harness without a database:
`scripts/pam_verify_ui_harness.py` (`HARNESS_PAM_SAMPLE` = folder with `seg.flac`, `seg.png`).

**Deploy:** `venv/bin/python -m scripts.init_pam_spectrogram_presets --apply` (any order:
without the table the page simply has no presets), then `shared-pam` → reference in biomon → HUP.
No new packages (scipy, soundfile, matplotlib are installed).

## Integration

This package is registered in biomon's `create_app()` factory as the `pam_bp` blueprint. It connects to a dedicated PostgreSQL database (`PAM_DATABASE_URL`) and uses institution-based access control inherited from the main app's `User` / `Institution` models.

For environment setup, deployment, and the full role hierarchy see the **[biomon README](https://github.com/yurastrus/biomon#readme)**.

---

## Downloadable report (Beta, since 2026-12-01)

`/<lang>/pam/report` builds a DOCX for one institution and a year or
any dates: overview and counting rules, effort map and table, Red Data Book of
Ukraine (RDBU) table, species table, one map per main species, seasonal and
diel charts.

- **Access** (since 2026-12-31): analysts, managers and admins
  (`REPORT_MIN_ROLE` in `report_routes.py`). Below admin the institutions
  offered are those the user has PAM access to (`access.allowed_institution_ids`).
  Coordinates, on the preview map and in the DOCX, are exact only for an admin
  and a manager of that institution, shifted by 100 m for the rest.
- **Figures**: `report_figures.py`, an identical copy of the camera-trap file (see
  `REPORT_FORMAT.md`, "Figures").
- **Minimum detections** (slider 1 to 100, default 5): a species with fewer
  detections in the period is left out of every table, map and total. Counted
  are detections (rows of `detections`, not detection days) that pass the other
  rules: confirmed ones only when "verified only" is ticked. The report names
  the minimum and how many species it left out.
- **RDBU species come first**: own section before the species list, first among
  the maps, all of them in the seasonal and diel charts (six species a chart,
  then the most frequent others). Every filter applies to them as well.

- **RDBU species need a confirmed detection** (since 2026-12-31), also in the
  automatic mode; the fact table says how many were left out for this reason.
- **Presence** at a recorder = detections on 2 or more days, or one confirmed.
  **Share of locations** counts recorders with 10 or more days, and is not given
  below 5 of them. Constants and formulas in `report_metrics.py`.
- **Comparison with earlier years** (switch, on by default; `report_compare.py`):
  the same calendar window of every year, a period crossing New Year is one
  season (`2025/26`), a period over a year has no comparison. Rules:
  - yearly numbers are automatic detections at the threshold plus confirmed ones,
    also in a verified-only report, whose species list stays verified;
  - the minimum has to be reached in one of the years; a year below it gets `†`;
  - no recordings = dash, not zero. The same for a year whose recordings were
    never run through the classifier that finds the species (amphibians without
    FrogNET), because nobody looked for it;
  - low-effort years (under 5 recorders with 10 days, or under a quarter of the
    best year's recorder-days) get `*` and are not used for the verdict;
  - "higher"/"lower" only when the 95 % bootstrap intervals over recorders do not
    overlap; for zero detection days the upper bound is 3 / effort;
  - different classifier versions between years are named in the report.
- File name ends in `_years_2023-2026` or `_single_period`.
- **Own score thresholds** (since 2026-12-31, `report_thresholds.py`): a species whose *current*
  evaluation has a p0.95 threshold from 50 or more verdicts uses it, not below 0.50, never above 0.99;
  the rest use the threshold of the page. The report lists them. `‡` marks a species whose checked
  detections (20 or more, all institutions) were mostly rejected.
- **Arrival and vocal activity** (`report_phenology.py`, last section): start = first of 7 days with
  3 or more days of 3 or more detections. `≤` / `≥`: listening was half as large before / after, so the
  date is a bound; `?` doubtful (long before the main activity, or a `‡` species); `(п)` / `(v)` a
  confirmed detection within 14 days. Arrivals are given for summer visitors only
  (`SUMMER_VISITORS`), not when heard before the period, nor first after 31 May.
  Dates come from automatic detections, also in a verified-only report.
- **Text per species** before its map: numbers of the tables in words, nothing interpreted.
- **To-do file** (`report_todo.py`, `<job>.todo.docx`, link next to the report, `?file=todo`): Red Data Book
  species nobody confirmed with their best unchecked clips (score 0.50 or more, one per location and day),
  doubtful arrivals, recorders silent for 14 or more days before the next visit or 60 without one, new and
  frequent species without confirmation, short and imprecise locations. File names of recordings are printed
  only for a reader who sees exact coordinates. Bats are left out (ultrasound). A failure here never costs the report.

- `report_kit.py`: territory boundaries from the host's `geodata` database
  (optional; partner layers first, then the DZK register by name), KML/KMZ
  upload (one report only), maps on OSM tiles fetched by the server (cache in
  `instance/report_tiles`, white background offline, `REPORT_BASEMAP=False`
  turns tiles off), DOCX writer, file-based job store (`instance/pam_reports`).
- `report_pam.py`: numbers from `gap_analysis.fetch_gap_data` + `apply_threshold`
  (record = detection day at the threshold set on the page, default 0.95;
  rejected detections never count, confirmed ones always), so they agree with
  the gap-analysis page. Species visibility follows `required_role`.
- The camera-trap module has its own independent copy (`shared-ct report_kit.py`).
- Needs `python-docx`, `matplotlib`, `shapely`, `Pillow`, `requests`.

## Blurred location coordinates (since 2026-12-07)

A recorder's exact position on a public map invites theft, so every location
carries a second point, `lat_public` / `lon_public`: the true point moved
exactly `BLUR_DISTANCE_M` (100 m) in a random direction. Logic in
`coord_privacy.py` (a copy of the shared-ct module).

- **Stored, not drawn per request.** A pam_db trigger
  (`pam_blur_location_coords`) fills the point on INSERT and draws a new one
  only when `lat`/`lon` change; an edit of the public columns alone is ignored.
- **Exact** for an admin and for a person who manages an institution the
  location belongs to. **Shifted** for everyone else, verifiers included
  (their read-only view of manage-locations too). Public locations are no
  exception.
- **Shifted where shown:** dashboard and species maps
  (`get-locations-map`, `get-unique-points`, so also the detailed Excel),
  manage-locations, `locations-with-status`, gap-analysis points,
  co-occurrence points and CSV (`x`/`y` too).
- **DwC data download:** exact for the institutions the person exports from;
  a public location of another institution goes out shifted with
  `coordinateUncertaintyInMeters` raised by the distance.
- **Analytics stay exact:** grid, kernels, co-occurrence distances and
  clusters, sun times and weather use the true point.
- A missing shifted point falls back to 2 decimals (~1 km), never the exact one.
- Changing the distance: edit `BLUR_DISTANCE_M`, then
  `python -m scripts.init_coord_blur --apply --recompute` (in biomon).

**Deploy:** `scripts.init_coord_blur --apply` BEFORE the code (queries select
the new columns), then this submodule → pointer in biomon.

## Deployment photos on service visits (since 2026-12-15)

Any service visit, whatever its purpose, can carry up to 10 photos of the spot
and the device, so a person who did not install it can find it. Code:
`deployment_photos.py` (storage, image processing, SQL) and
`static/js/visit_photos.js` (thumbnails, viewer, uploads). The other module
keeps its own copy of both (submodules never import each other).

- **Table** `service_visit_photos` (FK to `service_visits` ON DELETE CASCADE),
  created by `scripts.init_deployment_photos` in the host app. Without it the
  pages show no photos and the upload routes answer 503 (re-checked every minute).
- **Files**: `<DEPLOYMENT_PHOTOS_PATH>/pam/<location_id>/<visit_id>/<key>.jpg`
  plus `<key>_thumb.jpg`. Without the config key the root sits next to the
  module's data folder (`<volume>/deployment_photos`).
- Every upload is re-encoded: orientation applied, at most 2048 px, no EXIF
  (phone photos carry GPS). The browser shrinks it first to save the field signal.
- **Rights**: adding and deleting as editing the visit (author or admin);
  viewing for managers of the location and admins (the photos show the exact spot).
- Routes: `POST /<lang>/api/pam/service-visit/<id>/photos`, `POST /<lang>/api/pam/service-visit-photo/<id>/delete`,
  `GET /<lang>/pam/service-visit-photo/<id>/<thumb|full>`. The create route returns `visit_id`.
- The service plan rows carry `photos` (newest 8 of the location, newest visit first).

## Location ecoregions (since 2026-12-16)

The ecoregion is where a recorder stands, so it is a column of the location:
`locations.ecoregion_code` → `ecoregions (code, name_uk, name_en, sort_order)`
(migration `0014_location_ecoregions.sql`). Before, a location inherited the
home region of its institution (`institutions.ecoregion_uk` in the host
database), which put every recorder of a multi-region project in one region.
The institution still decides access; the region only decides which locations a
region filter selects.

* `ecoregions.py`: `ScopeSelection(institution_ids, ecoregions)` is what
  `_dashboard_institution_filter` returns when a region is picked;
  `get_institution_filter` turns it into "locations of the institutions OR
  locations in the regions" (a union), always inside the access condition, so a
  region never widens access. Region values are codes; the old institution-side
  name ("Розточчя") is accepted too, so saved links keep working.
* Region lists on the pickers (dashboards, soundscape, co-occurrence, sample
  upload buttons) are the regions of the locations the visitor can see.
* `/pam/manage-locations`: "Екорегіон" field in the location form. A new
  location takes the one home region its institutions agree on (in the browser
  and, if the form omits the field, on the server); the person can change it.
  `update-location` changes the region only when the payload has
  `ecoregion_code` (empty = no region).
* Backfill: `scripts.init_pam_location_ecoregions` (dry run, `--apply`) creates
  the schema and fills NULL regions from the institutions once. A location whose
  institutions name different regions stays empty and is listed. Reruns never
  overwrite a region set by hand.
* New region: insert a row into `ecoregions`; nothing else changes. The host
  `institutions.ecoregion_uk` should use the same `name_uk` to seed new locations.

Tests: `tests/test_pam_location_ecoregions.py` (filter on a throwaway PostgreSQL
via `pgserver`), `tests/test_pam_dashboard_ecoregions.py`.

## Coordinate quality of locations (since 2026-12-17)

`locations.coordinate_uncertainty_m` and `locations.coordinate_category`
(migration `0017_coordinate_quality.sql`, `scripts.init_coord_quality`), as in
shared-ct; `coord_quality.py` is an independent copy of the CT module. Every
recorder got 20 m / `exact`. The gap page (`fetch_gap_data(max_uncertainty_m=)`)
and the report maps skip imprecise locations, the DwC export takes the
uncertainty from the column (plus the blur for shifted points). PAM has no form
for centroids yet: every recorder was placed by GPS. Readers not yet filtered,
to do when centroids appear here: co-occurrence distances, biotope
auto-assignment, the map endpoints in `routes.py`, the SDM PAM atlas.

## License: GNU AGPL-3.0

Copyright (C) 2025–2026 Iurii Strus.

This program is free software: you can redistribute it and/or modify it under
the terms of the **GNU Affero General Public License, version 3** as published
by the Free Software Foundation. See the [LICENSE](LICENSE) file for the full
text (`SPDX-License-Identifier: AGPL-3.0-only`).

Because this is an AGPL-licensed network application: if you run a modified
version of this module on a server and let users interact with it over a
network, you must also make the complete corresponding source code of your
modified version available to those users (AGPL §13).

### Server-side audio processing (Beta, since 2026-12-24)

Recordings are uploaded to the server, classified by BirdNET there, and the audio is kept only
as long as the rules say. Two pages:

- `/<lang>/pam/audio-upload` (`pam_audio_upload.html`, `audio_upload.js`): made like the camera-trap upload
  page. Institution and location lists, map with date and count filters, new location, files or folder.
  Shows no queue, disk space or settings. Admins, and managers whose user id is in `pam_settings.audio_upload_user_ids` (comma-separated, no UI), for now; `AUDIO_UPLOAD_MIN_ROLE = 'manager'` in
  `audio_routes.py` opens the page and its hub card to managers, who then see only locations they manage.
- `/<lang>/pam/admin/audio` (`pam_audio_ingest.html`, admin only, linked from PAM administration): queue,
  retry, disk space, storage settings.

Managers can also upload through the API.

1. **Intake** (`audio_ingest.py`, `audio_routes.py`): the browser (or `pam-audio-sync/uploader`) sends
   one FLAC per request to `/api/pam/audio/upload`; the body is streamed to `<PAM_AUDIO_PATH>/inbox`
   (default `instance/pam_audio`; on the server the data volume), checked (FLAC header, rate ≤ 48 kHz,
   ≤ 300 MB, ≤ 3 h), SHA-256 stored, queued in `audio_uploads`. Name must contain `_YYYYMMDD_HHMMSS`.
   Free space below `audio_min_free_gb` (10, setting) first replaces the oldest classified and cut
   files, then refuses (507). Auth: admin, or HTTP Basic login of a manager for locations of institutions
   they manage (`audio_auth.py`; checked each request; 5 refused logins a minute per address, as on the login page).
   Each accepted upload calls the optional host hook `PAM_ON_AUDIO_UPLOAD`; biomon uses it to pause
   DeepFaune (`heartbeat_ai_pause`: 10 min lease, renewed by later files).
- `GET /<lang>/api/pam/audio/locations`: institutions and locations the caller may upload to (HTTP Basic or session);
  used by the desktop uploader (repo `pam-audio-sync`, `uploader/app.py`).
2. **Worker** (`audio_worker.py`, `flask pam-audio-worker`, cron every 10 min): runs BirdNET 3.0 and, on files
   inside the season of any frog species, FrogNET (`PAM_FROGNET_MODEL`, the folder names the version: `FrogNET_3/`)
   (`PAM_BIRDNET_PYTHON`, `PAM_BIRDNET_WORKERS`, species list `data/birdnet_species_list.txt`), never at
   the same time as DeepFaune (`/tmp/biomon-ai-batch.lock`). Writes `recordings` (even with 0 detections)
   and `detections` ≥ `species.audio_min_confidence`; 1 % of lower ones go to `audio_below_threshold_detections`.
3. **Cutting and retention** (`audio_cut.py`, `audio_retention.py`, same command): a stream. After every BirdNET
   portion (24 files) the classified files are drawn from, cut (9 s FLAC segments, 3 s + detection + 3 s, pending) and closed, however long
   the queue still is. Which detections: next section. Only then `cut_at` is set. A file goes after
   `synced_at`, or at once when marked `no_copy` (the owner has it already: header `X-No-Copy: 1` at upload, or
   `sync/no-copy` later, admin only), or `audio_keep_days` (14), or early when space is short. Segments stay until verified.
   **Verified segments** are deleted by a separate nightly command of the host, `flask pam-cleanup-segments`
   (`cleanup_completed_verifications(min_age_days=...)`): completed segments whose last vote is older than
   `PAM_SEGMENT_CLEANUP_DAYS` (1) become `archived`, audio and PNG go, votes and detections stay. Flagged segments
   and segments whose file is missing are left alone. `--dry-run` only counts.
4. **Sync to the owner's computer** (`audio_sync_routes.py`, admin only): summary per location
   (ready, processing, copied, lost, expiry), list (soonest deleted first; `exclude` locations, `after` for paging), download (HTTP Range), ack with size and SHA-256,
   `space` (room on the audio disk).
   Clients live in the separate repo `pam-audio-sync` (`uploader/` for managers; `owner/` for this machine: a second tab of the same window, and a console tool).

Deploy: `python -m scripts.init_pam_audio_ingest` (dry run, then `--apply`) BEFORE code; then code, HUP;
BirdNET venv on the data volume; cron line `*/10 * * * * cd /var/www/biomon && venv/bin/flask pam-audio-worker >> /home/yura/logs/pam_audio_worker.log 2>&1`.
Tests: `tests/test_pam_audio_{ingest,worker,cut,sync}.py`. UI harness: `scripts/pam_audio_ingest_ui_harness.py` (port 5089).
