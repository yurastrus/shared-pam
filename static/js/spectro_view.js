// SPDX-License-Identifier: AGPL-3.0-only
/*
 * Spectrogram settings on the PAM verification page (2026-12-17).
 *
 * - 1-3 frequency bands (two-handle sliders), shown as strips one above the other;
 * - band presets from pam_db: global ones (everyone picks, only an admin saves /
 *   deletes) and personal ones (any verifier saves, only the owner sees / deletes);
 * - colour map, "remove steady noise" (image only) and contrast;
 * - "cleaned sound": a band filter in the browser (Web Audio), files untouched;
 * - page dark theme.
 *
 * The default view (whole range, magma, nothing else) keeps the cached image of
 * the old route; every other view is rendered on the fly by
 * /audio/spectrograms/<id>/view. Choices (and the theme) are kept in pam_db per user
 * (/api/pam/spectrogram-settings, read into the page as cfg.savedSettings) and in this
 * browser (localStorage) as a fallback when the server copy is missing.
 *
 * Usage: PamSpectro.init({...}) once; PamSpectro.imageUrl(segment) for every segment.
 */
(function () {
    'use strict';

    const STORE_KEY = 'pam-spectro-view-v1';
    const THEME_KEY = 'pam-verify-theme';
    const MAX_BANDS = 3;
    const MIN_WIDTH = 100;           // Hz, as spectro_view.MIN_BAND_WIDTH_HZ
    const STEP = 100;                // Hz per slider step
    const DEFAULT_TOP = 12000;       // Hz, slider default when the rate is unknown
    const CLEAN_HIGHPASS = 500;      // Hz, cleaned sound without chosen bands

    const DEFAULTS = {bands: null, presetId: null, cmap: 'magma', denoise: false, contrast: 0, cleanAudio: false};

    let cfg = null;
    let state = Object.assign({}, DEFAULTS);
    let nyquist = DEFAULT_TOP;
    let presets = [];
    let changeTimer = null;
    let syncTimer = null;
    let serverSync = true;           // false after the server says the table is missing
    let canSavePersonal = false;
    let audioGraph = null;           // {ctx, src, filters: [...], out}

    function load() {
        // The server copy wins: it follows the login to other browsers and devices.
        const server = cfg.savedSettings;
        if (server && typeof server === 'object') {
            const copy = Object.assign({}, server);
            delete copy.theme;
            state = Object.assign({}, DEFAULTS, copy);
            try {
                localStorage.setItem(STORE_KEY, JSON.stringify(state));
                if (server.theme) localStorage.setItem(THEME_KEY, server.theme);
            } catch (e) { /* private mode */ }
        } else {
            try {
                const saved = JSON.parse(localStorage.getItem(STORE_KEY) || 'null');
                if (saved && typeof saved === 'object') state = Object.assign({}, DEFAULTS, saved);
            } catch (e) { /* unreadable: defaults */ }
        }
        if (!Array.isArray(state.bands) || !state.bands.length) state.bands = null;
    }
    function currentTheme() {
        return document.body.classList.contains('dark-theme') ? 'dark' : 'light';
    }
    function save() {
        try { localStorage.setItem(STORE_KEY, JSON.stringify(state)); } catch (e) { /* private mode */ }
        // One request a second at most while sliders move.
        if (!serverSync || !cfg.settingsUrl) return;
        clearTimeout(syncTimer);
        syncTimer = setTimeout(() => {
            const body = Object.assign({}, state, {theme: currentTheme()});
            fetch(cfg.settingsUrl, {
                method: 'PUT', credentials: 'same-origin',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': cfg.csrf},
                body: JSON.stringify(body),
            }).then(r => { if (r.status === 503) serverSync = false; })
              .catch(() => { /* offline: the browser copy is enough */ });
        }, 1000);
    }

    function isDefaultView() {
        return state.bands === null && state.cmap === 'magma' && !state.denoise && Number(state.contrast) === 0;
    }

    function khz(hz) {
        const v = hz / 1000;
        return (Math.round(v * 10) / 10).toLocaleString(cfg.lang === 'uk' ? 'uk-UA' : 'en-GB');
    }

    function shownBands() {
        // What the sliders show: the chosen bands, or the whole range (capped at 12 kHz).
        return state.bands ? state.bands : [[0, Math.min(DEFAULT_TOP, nyquist)]];
    }

    // --- Image URL ---------------------------------------------------------------

    function imageUrl(segment) {
        if (isDefaultView()) return cfg.defaultUrl(segment.segment_id);
        const params = new URLSearchParams();
        if (state.bands) params.set('bands', state.bands.map(b => Math.round(b[0]) + '-' + Math.round(b[1])).join(','));
        if (state.cmap !== 'magma') params.set('cmap', state.cmap);
        if (state.denoise) params.set('denoise', '1');
        if (Number(state.contrast)) params.set('contrast', String(state.contrast));
        if (document.body.classList.contains('dark-theme')) params.set('dark', '1');
        return cfg.viewUrl(segment.segment_id) + '?' + params.toString();
    }

    function changed(reload) {
        save();
        renderControls();
        applyAudioFilter();
        if (reload === false) return;
        clearTimeout(changeTimer);
        changeTimer = setTimeout(() => cfg.onChange && cfg.onChange(), 250);
    }

    // --- Controls ------------------------------------------------------------------

    function el(tag, attrs, children) {
        const node = document.createElement(tag);
        Object.entries(attrs || {}).forEach(([k, v]) => {
            if (k === 'text') node.textContent = v;
            else if (k === 'class') node.className = v;
            else node.setAttribute(k, v);
        });
        (children || []).forEach(c => node.appendChild(c));
        return node;
    }

    function setBands(bands) {
        state.bands = bands;
        state.presetId = null;
    }

    function bandRow(index, band) {
        const top = Math.max(nyquist, band[1]);
        const lo = el('input', {type: 'range', min: 0, max: top, step: STEP, value: band[0],
                                'aria-label': cfg.t.lowLimit + ' ' + (index + 1)});
        const hi = el('input', {type: 'range', min: 0, max: top, step: STEP, value: band[1],
                                'aria-label': cfg.t.highLimit + ' ' + (index + 1)});
        const label = el('span', {class: 'spectro-band-label', text: khz(band[0]) + '–' + khz(band[1]) + ' ' + cfg.t.khz});
        const fill = el('span', {class: 'spectro-range-fill'});
        const track = el('div', {class: 'spectro-range'}, [el('span', {class: 'spectro-range-track'}), fill, lo, hi]);
        function paint(a, b) {
            fill.style.left = (100 * a / top) + '%';
            fill.style.width = (100 * (b - a) / top) + '%';
            label.textContent = khz(a) + '–' + khz(b) + ' ' + cfg.t.khz;
        }
        function values(moved) {
            let a = Number(lo.value), b = Number(hi.value);
            if (b - a < MIN_WIDTH) {
                if (moved === lo) { a = Math.max(0, b - MIN_WIDTH); lo.value = a; }
                else { b = Math.min(top, a + MIN_WIDTH); hi.value = b; }
            }
            return [a, b];
        }
        [lo, hi].forEach(input => {
            input.addEventListener('input', () => { const v = values(input); paint(v[0], v[1]); });
            input.addEventListener('change', () => {
                const v = values(input);
                const bands = shownBands().map(b => b.slice());
                bands[index] = v;
                setBands(bands);
                changed();
            });
        });
        paint(band[0], band[1]);
        const children = [el('span', {class: 'spectro-band-name', text: cfg.t.band + ' ' + (index + 1)}), track, label];
        if (state.bands && state.bands.length > 1) {
            const remove = el('button', {type: 'button', class: 'spectro-mini-btn', title: cfg.t.removeBand,
                                         'aria-label': cfg.t.removeBand, text: '×'});
            remove.addEventListener('click', () => {
                const bands = state.bands.filter((_, i) => i !== index);
                setBands(bands.length ? bands : null);
                changed();
            });
            children.push(remove);
        }
        return el('div', {class: 'spectro-band-row'}, children);
    }

    function renderControls() {
        const root = cfg.root;
        const list = root.querySelector('.spectro-bands');
        list.innerHTML = '';
        shownBands().forEach((band, i) => list.appendChild(bandRow(i, band)));
        root.querySelector('.spectro-add-band').disabled = shownBands().length >= MAX_BANDS;

        const presetSelect = root.querySelector('.spectro-preset');
        presetSelect.innerHTML = '';
        presetSelect.appendChild(el('option', {value: '', text: cfg.t.wholeRange}));
        const globals = presets.filter(p => p.scope !== 'mine');
        const mine = presets.filter(p => p.scope === 'mine');
        const option = p => el('option', {value: String(p.id), text: p.name});
        if (mine.length) {
            presetSelect.appendChild(el('optgroup', {label: cfg.t.globalPresets}, globals.map(option)));
            presetSelect.appendChild(el('optgroup', {label: cfg.t.myPresets}, mine.map(option)));
        } else {
            globals.forEach(p => presetSelect.appendChild(option(p)));
        }
        if (state.bands && !presets.some(p => p.id === state.presetId)) {
            presetSelect.appendChild(el('option', {value: 'custom', text: cfg.t.customSet}));
            presetSelect.value = 'custom';
        } else {
            presetSelect.value = state.bands ? String(state.presetId) : '';
        }
        const canSave = canSavePersonal || cfg.canEditPresets;
        root.querySelector('.spectro-preset-row').hidden = !presets.length && !canSave;
        const current = presets.find(p => p.id === state.presetId);
        const del = root.querySelector('.spectro-preset-delete');
        if (del) del.hidden = !(state.bands && current && current.can_delete);
        const unsaved = !!state.bands && !current;
        const saveBtn = root.querySelector('.spectro-preset-save');
        if (saveBtn) saveBtn.hidden = !(unsaved && canSave);
        // An admin chooses "only for me" / "for everyone"; without the personal
        // schema only "for everyone" exists, so the choice is hidden.
        const scope = root.querySelector('.spectro-preset-scope');
        if (scope) scope.hidden = !(unsaved && cfg.canEditPresets && canSavePersonal);

        root.querySelector('.spectro-cmap').value = state.cmap;
        root.querySelector('.spectro-denoise').checked = !!state.denoise;
        root.querySelector('.spectro-contrast').value = state.contrast;
        root.querySelector('.spectro-clean-audio').checked = !!state.cleanAudio;
        root.querySelector('.spectro-reset').disabled = isDefaultView() && !state.cleanAudio;
        const summary = cfg.summary;
        if (summary) summary.classList.toggle('spectro-custom', !isDefaultView() || !!state.cleanAudio);
    }

    function bindStatic() {
        const root = cfg.root;
        root.querySelector('.spectro-add-band').addEventListener('click', () => {
            const bands = shownBands().map(b => b.slice());
            if (bands.length >= MAX_BANDS) return;
            const top = Math.min(DEFAULT_TOP, nyquist);
            bands.push([Math.round(top * 0.1 / STEP) * STEP, Math.round(top * 0.35 / STEP) * STEP]);
            setBands(bands);
            changed();
        });
        root.querySelector('.spectro-preset').addEventListener('change', function () {
            if (this.value === 'custom') return;
            if (!this.value) { setBands(null); changed(); return; }
            const preset = presets.find(p => String(p.id) === this.value);
            if (!preset) return;
            state.bands = preset.bands.map(b => [Number(b[0]), Number(b[1])]);
            state.presetId = preset.id;
            changed();
        });
        root.querySelector('.spectro-cmap').addEventListener('change', function () { state.cmap = this.value; changed(); });
        root.querySelector('.spectro-denoise').addEventListener('change', function () { state.denoise = this.checked; changed(); });
        root.querySelector('.spectro-contrast').addEventListener('change', function () { state.contrast = Number(this.value); changed(); });
        root.querySelector('.spectro-clean-audio').addEventListener('change', function () {
            state.cleanAudio = this.checked;
            if (state.cleanAudio) buildAudioGraph();    // a user gesture: the audio context may start
            changed(false);
        });
        root.querySelector('.spectro-reset').addEventListener('click', () => {
            state = Object.assign({}, DEFAULTS);
            changed();
        });
        const saveBtn = root.querySelector('.spectro-preset-save');
        if (saveBtn) saveBtn.addEventListener('click', savePreset);
        const delBtn = root.querySelector('.spectro-preset-delete');
        if (delBtn) delBtn.addEventListener('click', deletePreset);
    }

    // --- Presets ---------------------------------------------------------------------

    function fetchPresets() {
        return fetch(cfg.presetsUrl, {credentials: 'same-origin'})
            .then(r => r.ok ? r.json() : {presets: []})
            .then(data => { presets = data.presets || []; canSavePersonal = !!data.can_save_personal; })
            .catch(() => { presets = []; canSavePersonal = false; })
            .then(() => {
                // A saved preset that was deleted meanwhile stays as a custom set.
                if (state.presetId && !presets.some(p => p.id === state.presetId)) state.presetId = null;
                renderControls();
            });
    }

    function savePreset() {
        if (!state.bands) return;
        const scopeSelect = cfg.root.querySelector('.spectro-preset-scope');
        let scope = 'mine';
        if (cfg.canEditPresets) scope = canSavePersonal ? (scopeSelect ? scopeSelect.value : 'mine') : 'global';
        // A global preset is shown in both languages; a personal one needs one name.
        const nameUk = prompt(scope === 'global' ? cfg.t.presetNameUk : cfg.t.presetName);
        if (!nameUk || !nameUk.trim()) return;
        const nameEn = scope === 'global' ? (prompt(cfg.t.presetNameEn) || '') : '';
        fetch(cfg.presetsUrl, {
            method: 'POST', credentials: 'same-origin',
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': cfg.csrf},
            body: JSON.stringify({name_uk: nameUk.trim(), name_en: nameEn.trim(), bands: state.bands, scope}),
        }).then(r => r.json().then(data => ({ok: r.ok, data})))
          .then(({ok, data}) => {
              if (!ok) { alert(data.error || cfg.t.presetError); return; }
              state.presetId = data.preset.id;
              save();
              return fetchPresets();
          }).catch(() => alert(cfg.t.presetError));
    }

    function deletePreset() {
        const preset = presets.find(p => p.id === state.presetId);
        if (!preset || !confirm(cfg.t.presetDeleteConfirm + ' «' + preset.name + '»?')) return;
        fetch(cfg.presetsUrl + '/' + preset.id, {
            method: 'DELETE', credentials: 'same-origin', headers: {'X-CSRFToken': cfg.csrf},
        }).then(r => {
            if (!r.ok) { alert(cfg.t.presetError); return; }
            state.presetId = null;     // the bands stay on screen as a custom set
            save();
            return fetchPresets();
        }).catch(() => alert(cfg.t.presetError));
    }

    // --- Cleaned sound (Web Audio) -------------------------------------------------
    // Once an <audio> element is routed through an AudioContext it plays only
    // through it, so the graph is built on a user gesture (the toggle, or the
    // first click / key press when the setting was remembered), when the context
    // is allowed to run. Switching off reconnects the source straight to the output.

    function buildAudioGraph() {
        if (audioGraph || !cfg.audio) return;
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return;
        try {
            const ctx = new Ctx();
            const src = ctx.createMediaElementSource(cfg.audio);
            const mk = type => { const f = ctx.createBiquadFilter(); f.type = type; f.Q.value = Math.SQRT1_2; return f; };
            const filters = [mk('highpass'), mk('highpass'), mk('lowpass'), mk('lowpass')];
            for (let i = 0; i < filters.length - 1; i++) filters[i].connect(filters[i + 1]);
            filters[filters.length - 1].connect(ctx.destination);
            audioGraph = {ctx, src, filters};
            cfg.audio.addEventListener('play', () => { if (ctx.state !== 'running') ctx.resume(); });
            if (ctx.state !== 'running') ctx.resume();
            applyAudioFilter();
        } catch (e) {
            console.warn('Cleaned sound unavailable:', e);
            audioGraph = null;
        }
    }

    function applyAudioFilter() {
        if (!audioGraph) return;
        const {ctx, src, filters} = audioGraph;
        src.disconnect();
        if (!state.cleanAudio) {
            src.connect(ctx.destination);
            return;
        }
        const limit = ctx.sampleRate / 2 - 1;
        let low = CLEAN_HIGHPASS, high = limit;
        if (state.bands) {
            low = Math.min(...state.bands.map(b => b[0]));
            high = Math.max(...state.bands.map(b => b[1]));
        }
        filters[0].frequency.value = filters[1].frequency.value = Math.max(10, Math.min(low, limit));
        filters[2].frequency.value = filters[3].frequency.value = Math.max(20, Math.min(high, limit));
        src.connect(filters[0]);
    }

    // --- Theme -------------------------------------------------------------------------

    function applyTheme(theme) {
        document.body.classList.toggle('dark-theme', theme === 'dark');
        if (cfg && cfg.themeButton) {
            const dark = theme === 'dark';
            cfg.themeButton.textContent = dark ? '☀️' : '🌙';
            cfg.themeButton.title = dark ? cfg.t.lightTheme : cfg.t.darkTheme;
            cfg.themeButton.setAttribute('aria-label', cfg.themeButton.title);
            cfg.themeButton.setAttribute('aria-pressed', String(dark));
        }
    }

    function initTheme() {
        let theme = 'light';
        try { theme = localStorage.getItem(THEME_KEY) || 'light'; } catch (e) { /* defaults */ }
        applyTheme(theme);
        if (!cfg.themeButton) return;
        cfg.themeButton.addEventListener('click', () => {
            const next = document.body.classList.contains('dark-theme') ? 'light' : 'dark';
            try { localStorage.setItem(THEME_KEY, next); } catch (e) { /* private mode */ }
            applyTheme(next);
            save();                                    // the theme goes to the server copy too
            // A custom image carries the theme in its frame; the cached default does not.
            if (!isDefaultView() && cfg.onChange) cfg.onChange();
        });
    }

    // --- Public --------------------------------------------------------------------------

    function init(options) {
        cfg = options;
        load();
        initTheme();
        bindStatic();
        renderControls();
        fetchPresets();
        if (state.cleanAudio) {
            const start = () => {
                document.removeEventListener('pointerdown', start, true);
                document.removeEventListener('keydown', start, true);
                buildAudioGraph();
            };
            document.addEventListener('pointerdown', start, true);
            document.addEventListener('keydown', start, true);
        }
    }

    // --- Pointer read-out (time and frequency under the mouse, 2026-12-17) ---------
    // Mirrors spectro_view.vertical_layout / strip_heights; test_pam_spectro_view checks
    // these numbers against the Python constants.
    const HZ_PER_CM = 500, MAX_PLOT_IN = 5.0, MIN_STRIP_IN = 0.6, STRIP_GAP_IN = 0.2,
          SINGLE_STRIP_IN = 2.25, BOTTOM_MARGIN_IN = 0.6, TOP_MARGIN_IN = 0.15;
    const PLOT_LEFT = 0.12, PLOT_RIGHT = 0.984;          // shared horizontal geometry
    const DEFAULT_AXES_TOP = 0.95, DEFAULT_AXES_BOTTOM = 0.20;   // default cached image

    // Bands of the image at ``src`` as the server draws them: clamped to Nyquist,
    // highest first. Default image = one linear strip 0..Nyquist.
    function layoutFor(src, nyq) {
        let bands = null;
        const q = src.indexOf('?');
        if (src.indexOf('/view') !== -1 && q !== -1) {
            const raw = new URLSearchParams(src.slice(q + 1)).get('bands');
            if (raw) bands = raw.split(',').map(p => p.split('-').map(Number))
                                .filter(b => b.length === 2 && b[1] > b[0]);
        } else if (src.indexOf('/view') === -1) {
            return [{lo: 0, hi: nyq, top: 1 - DEFAULT_AXES_TOP, bottom: 1 - DEFAULT_AXES_BOTTOM}];
        }
        if (bands && bands.length) {
            bands = bands.filter(b => b[0] < nyq - MIN_WIDTH / 2).map(b => [b[0], Math.min(b[1], nyq)]);
            bands.sort((a, b) => (b[1] - a[1]) || ((b[1] - b[0]) - (a[1] - a[0])));
        }
        if (!bands || !bands.length) bands = [[0, nyq]];
        let strips;
        if (bands.length === 1) {
            strips = [SINGLE_STRIP_IN];
        } else {
            const total = bands.reduce((s, b) => s + (b[1] - b[0]), 0);
            const inPerHz = Math.min(1 / (HZ_PER_CM * 2.54), MAX_PLOT_IN / total);
            strips = bands.map(b => Math.max(MIN_STRIP_IN, (b[1] - b[0]) * inPerHz));
        }
        const gap = bands.length > 1 ? STRIP_GAP_IN : 0;
        const height = BOTTOM_MARGIN_IN + TOP_MARGIN_IN + strips.reduce((s, h) => s + h, 0) + gap * (bands.length - 1);
        let y = TOP_MARGIN_IN;
        return bands.map((b, i) => {
            const out = {lo: b[0], hi: b[1], top: y / height, bottom: (y + strips[i]) / height};
            y += strips[i] + gap;
            return out;
        });
    }

    // {seconds, hz} under the pointer, or null outside the plot. hz is null in the
    // gaps between strips or when the sample rate is unknown.
    function pointerAt(img, clientX, clientY, duration, sampleRate) {
        const r = img.getBoundingClientRect();
        if (!r.width || !r.height || !(duration > 0)) return null;
        const fx = (clientX - r.left) / r.width, fy = (clientY - r.top) / r.height;
        if (fx < PLOT_LEFT || fx > PLOT_RIGHT) return null;
        const seconds = (fx - PLOT_LEFT) / (PLOT_RIGHT - PLOT_LEFT) * duration;
        let hz = null;
        if (sampleRate > 0) {
            const strips = layoutFor(img.getAttribute('src') || '', sampleRate / 2);
            if (fy < strips[0].top || fy > strips[strips.length - 1].bottom) return null;   // margins
            const strip = strips.find(s => fy >= s.top && fy <= s.bottom);
            if (strip) hz = strip.hi - (fy - strip.top) / (strip.bottom - strip.top) * (strip.hi - strip.lo);
        }
        return {seconds, hz};
    }

    function setSegment(segment) {
        const rate = Number(segment && segment.sample_rate);
        const next = rate > 0 ? rate / 2 : DEFAULT_TOP;
        if (next !== nyquist) {
            nyquist = next;
            renderControls();
        }
    }

    window.PamSpectro = {init, imageUrl, setSegment, pointerAt, layoutFor, isDefaultView: () => isDefaultView()};
})();
