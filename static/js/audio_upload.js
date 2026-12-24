// SPDX-License-Identifier: AGPL-3.0-only
// PAM audio upload page: institution and location (list or map), then convert recordings to
// FLAC in the browser and send them. The map part follows the camera-trap upload page.
// Uses PamFlac (flac_encode.js), PamMarkerSpread (marker_spread.js), Leaflet, jQuery, select2.
$(function () {
    'use strict';
    const cfg = window.PAM_AUDIO_UPLOAD, T = cfg.text, locations = cfg.locations;
    const CSRF = $('#csrf-field').val();
    const PARALLEL = 4, RETRIES = 2, PREVIEW = 200, MAX_ERRORS = 100;
    const el = (id) => document.getElementById(id);
    const show = (id, on) => { el(id).hidden = !on; };

    // One core stays free for the page and the rest of the computer.
    const WORKERS = Math.max(1, Math.min(PARALLEL, (navigator.hardwareConcurrency || 4) - 1));
    let files = [], encoder = null, running = false, stopped = false, outOfSpace = false;
    let activeId = null, creating = false, draftMarker = null;

    // ── Location list ────────────────────────────────────────────────────
    const byId = (id) => locations.find((l) => String(l.id) === String(id));
    const inInstitution = (loc, inst) => !inst || loc.institution_ids.includes(Number(inst));

    function fillLocations() {
        const inst = $('#institution-select').val(), $sel = $('#location-select');
        $sel.empty().append(new Option(T.pick, ''));
        locations.filter((l) => inInstitution(l, inst)).forEach((l) => $sel.append(new Option(l.name, l.id)));
        $sel.append(new Option(T.new_location, 'new'));
    }
    fillLocations();
    $('#institution-select').select2({ width: '100%' });
    $('#location-select').select2({ width: '100%' });

    // ── Map ──────────────────────────────────────────────────────────────
    const CM = 'https://raw.githubusercontent.com/pointhi/leaflet-color-markers/master/img/';
    const icon = (url, url2) => L.icon({
        iconUrl: url, iconRetinaUrl: url2,
        shadowUrl: 'https://unpkg.com/leaflet@1.9.4/dist/images/marker-shadow.png',
        iconSize: [25, 41], iconAnchor: [12, 41], popupAnchor: [1, -34], shadowSize: [41, 41],
    });
    const ICONS = {
        blue: icon('https://unpkg.com/leaflet@1.9.4/dist/images/marker-icon.png',
                   'https://unpkg.com/leaflet@1.9.4/dist/images/marker-icon-2x.png'),
        red: icon(CM + 'marker-icon-red.png', CM + 'marker-icon-2x-red.png'),
        grey: icon(CM + 'marker-icon-grey.png', CM + 'marker-icon-2x-grey.png'),
        green: icon(CM + 'marker-icon-green.png', CM + 'marker-icon-2x-green.png'),
    };
    const iconFor = (loc) => (loc.recording_count ? ICONS.blue : ICONS.grey);

    const map = L.map('map').setView([49.8, 23.6], 9);
    const osm = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors' });
    const esri = 'https://server.arcgisonline.com/ArcGIS/rest/services/';
    const satellite = L.layerGroup([
        L.tileLayer(esri + 'World_Imagery/MapServer/tile/{z}/{y}/{x}', {
            maxZoom: 19, attribution: 'Tiles &copy; Esri &mdash; Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community' }),
        L.tileLayer(esri + 'Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}', { maxZoom: 19 }),
    ]);
    osm.addTo(map);
    L.control.layers({ [T.osm]: osm, [T.satellite]: satellite }).addTo(map);

    const markers = {};
    let spread = null;
    function addMarker(loc) {
        const tip = document.createElement('div');
        const name = document.createElement('strong');
        name.textContent = loc.name;
        tip.append(name, document.createElement('br'), `${T.recordings}: ${loc.recording_count}`);
        const m = L.marker([loc.latitude, loc.longitude], { icon: iconFor(loc) });
        m.bindTooltip(tip, { direction: 'top', offset: [0, -30] });
        // A click on a stacked pin first fans the stack out (marker_spread.js).
        m.on('click', () => { if (!running && !spread.consumeClick(m)) $('#location-select').val(loc.id).trigger('change'); });
        markers[loc.id] = m;
        m.addTo(map);
    }
    locations.forEach(addMarker);
    spread = PamMarkerSpread.attach(map, () => Object.values(markers), { autoZoom: 15 });

    // ── Map filters (what is drawn; the location list follows the institution only) ──
    const maxCount = Math.max(0, ...locations.map((l) => l.recording_count));
    function isoDaysAgo(days) {
        const d = new Date(); d.setDate(d.getDate() - days);
        return d.toISOString().slice(0, 10);
    }
    function resetFilters() {
        $('#filter-date-start').val(isoDaysAgo(365));
        $('#filter-date-end').val(isoDaysAgo(0));
        $('#filter-count-min').attr('max', maxCount).val(0);
        $('#filter-count-max').attr('max', maxCount).val(maxCount);
        syncCount();
    }
    function syncCount() {
        const lo = +$('#filter-count-min').val(), hi = +$('#filter-count-max').val(), span = maxCount || 1;
        $('#filter-count-label').text(`${lo} – ${hi}`);
        $('#filter-count-fill').css({ left: 100 * lo / span + '%', width: 100 * (hi - lo) / span + '%' });
        // Both thumbs at the far right: the left one on top, else it cannot be dragged back.
        $('#filter-count-min').css('z-index', lo >= maxCount ? 2 : 1);
    }
    function applyFilters(fit) {
        const inst = $('#institution-select').val();
        const from = $('#filter-date-start').val(), to = $('#filter-date-end').val();
        const lo = +$('#filter-count-min').val(), hi = +$('#filter-count-max').val();
        const visible = [];
        locations.forEach((loc) => {
            const m = markers[loc.id], n = loc.recording_count;
            const inDates = !loc.date_start || ((!to || loc.date_start <= to) && (!from || loc.date_end >= from));
            // The chosen location stays on the map whatever the filters say.
            if (loc.id === activeId || (inInstitution(loc, inst) && n >= lo && n <= hi && inDates)) {
                if (!map.hasLayer(m)) map.addLayer(m);
                visible.push(m);
            } else if (map.hasLayer(m)) {
                map.removeLayer(m);
            }
        });
        if (fit && visible.length) {
            map.fitBounds(L.featureGroup(visible).getBounds().pad(0.1), { animate: false, maxZoom: 15 });
        }
        spread.refresh();
    }
    resetFilters();
    applyFilters(true);
    $('#filter-date-start, #filter-date-end').on('change', () => applyFilters(true));
    $('#filter-count-min, #filter-count-max').on('input', function () {
        const $lo = $('#filter-count-min'), $hi = $('#filter-count-max');
        if (+$lo.val() > +$hi.val()) { if (this === $lo[0]) $lo.val($hi.val()); else $hi.val($lo.val()); }
        syncCount();
        applyFilters(false);
    });
    $('#filter-reset').on('click', () => { resetFilters(); applyFilters(true); });

    // ── Choosing a location ──────────────────────────────────────────────
    function markActive(id) {
        const before = activeId && byId(activeId);
        if (before) markers[before.id].setIcon(iconFor(before)).setZIndexOffset(0);
        activeId = id;
        if (id) markers[id].setIcon(ICONS.red).setZIndexOffset(1000);
    }
    $('#institution-select').on('change', function () {
        const chosen = $('#location-select').val();
        fillLocations();
        const loc = byId(chosen);
        if (chosen === 'new' || (loc && inInstitution(loc, this.value))) {
            $('#location-select').val(chosen).trigger('change.select2');
        } else {
            $('#location-select').val('').trigger('change');
        }
        applyFilters(true);
    });
    $('#location-select').on('change', function () {
        const loc = byId(this.value);
        setCreating(this.value === 'new');
        show('upload-result', false);
        show('upload-errors', false);
        markActive(loc ? loc.id : null);
        show('location-info', !!loc);
        if (loc) {
            const inst = $('#institution-select').val();
            if (loc.institution_ids.length && (!inst || !inInstitution(loc, inst))) {
                const target = loc.institution_ids.find((i) => $(`#institution-select option[value="${i}"]`).length);
                if (target) $('#institution-select').val(target).trigger('change');
            }
            el('location-info').textContent = `${loc.latitude.toFixed(5)}, ${loc.longitude.toFixed(5)} · ${T.recordings}: ${loc.recording_count}`;
            applyFilters(false);
            map.panTo([loc.latitude, loc.longitude]);
        }
        checkReady();
    });

    // ── New location ─────────────────────────────────────────────────────
    const number = (id) => { const v = $(id).val().trim().replace(',', '.'); return v === '' ? NaN : Number(v); };
    function setCreating(on) {
        creating = on;
        show('create-loc-panel', on);
        show('new-loc-error', false);
        map.getContainer().style.cursor = on ? 'crosshair' : '';
        if (!on) {
            $('#new-loc-name, #new-loc-lat, #new-loc-lon').val('');
            drawDraft();
        }
    }
    function drawDraft() {
        const lat = number('#new-loc-lat'), lon = number('#new-loc-lon');
        if (draftMarker) { map.removeLayer(draftMarker); draftMarker = null; }
        if (Math.abs(lat) <= 90 && Math.abs(lon) <= 180) {
            draftMarker = L.marker([lat, lon], { icon: ICONS.green }).addTo(map);
        }
    }
    map.on('click', (e) => {
        if (!creating) return;
        $('#new-loc-lat').val(e.latlng.lat.toFixed(6));
        $('#new-loc-lon').val(e.latlng.lng.toFixed(6));
        drawDraft();
    });
    $('#new-loc-lat, #new-loc-lon').on('change', drawDraft);
    $('#new-loc-cancel').on('click', () => $('#location-select').val('').trigger('change'));
    function createError(msg) { el('new-loc-error').textContent = msg; show('new-loc-error', true); }
    $('#new-loc-save').on('click', async function () {
        const inst = $('#institution-select').val(), name = $('#new-loc-name').val().trim();
        const lat = number('#new-loc-lat'), lon = number('#new-loc-lon');
        if (!inst) return createError(T.need_institution);
        if (!name || !(Math.abs(lat) <= 90 && Math.abs(lon) <= 180)) return createError(T.need_fields);
        this.disabled = true;
        try {
            const r = await post(cfg.createUrl, JSON.stringify({ name, lat, lon, institution_ids: [Number(inst)] }),
                { 'Content-Type': 'application/json' });
            if (!r.data.success) return createError(r.data.error || `${T.server_error} (${r.status})`);
            const loc = { id: r.data.location_id, name, latitude: lat, longitude: lon,
                          institution_ids: [Number(inst)], recording_count: 0, date_start: null, date_end: null };
            locations.push(loc);
            addMarker(loc);
            fillLocations();
            $('#location-select').val(loc.id).trigger('change');
        } catch (e) {
            createError(T.no_connection);
        } finally {
            this.disabled = false;
        }
    });

    // ── Files ────────────────────────────────────────────────────────────
    const hasDate = (name) => /_\d{8}_\d{6}[A-Za-z]?\.[A-Za-z0-9]+$/.test(name);

    function setFiles(list) {
        files = Array.from(list).filter((f) => /\.(wav|flac)$/i.test(f.name))
            .sort((a, b) => a.name.localeCompare(b.name));
        const bad = files.filter((f) => !hasDate(f.name)).length;
        const mb = files.reduce((s, f) => s + f.size, 0) / 1048576;
        el('badge-selected').textContent = `${files.length} ${T.files}, ${mb < 1024 ? mb.toFixed(0) + ' MB' : (mb / 1024).toFixed(1) + ' GB'}`;
        el('badge-bad').textContent = `${bad} ${T.badname}`;
        show('badge-bad', bad > 0);
        const box = el('file-list');
        box.replaceChildren(...files.slice(0, PREVIEW).map((f) => fileRow(
            f.webkitRelativePath || f.name, `${(f.size / 1048576).toFixed(1)} MB`)));
        if (files.length > PREVIEW) box.append(fileRow(`... ${T.more} ${files.length - PREVIEW} ${T.files}`, ''));
        show('file-list', files.length > 0);
        show('file-summary-row', list.length > 0);
        show('upload-result', false);
        show('upload-errors', false);
        checkReady();
    }
    function fileRow(name, right) {
        const row = document.createElement('div'), a = document.createElement('span'), b = document.createElement('span');
        row.className = 'file-item'; a.className = 'file-name'; b.className = 'file-size';
        a.textContent = a.title = name; b.textContent = right;
        row.append(a, b);
        return row;
    }
    // Clearing the value lets the same folder be picked again.
    $('#file-input, #folder-input').on('change', function () { setFiles(this.files); this.value = ''; });
    $('#clear-files-btn').on('click', () => setFiles([]));

    // ── Upload ───────────────────────────────────────────────────────────
    function checkReady() {
        el('upload-btn').disabled = !cfg.allowed || running || !activeId || !files.some((f) => hasDate(f.name));
    }
    async function post(url, body, headers) {
        const r = await fetch(url, { method: 'POST', credentials: 'same-origin', body,
            headers: Object.assign({ 'X-CSRFToken': CSRF }, headers) });
        let data = {};
        try { data = await r.json(); } catch (e) { /* not JSON */ }
        return { status: r.status, data };
    }

    /** 'sent' | 'skipped' | 'nospace' | {error, retry} */
    async function sendOne(file, locationId) {
        let blob;
        if (file.size > cfg.maxFileMb * 1048576 && /\.flac$/i.test(file.name)) {
            return { error: `> ${cfg.maxFileMb} MB`, retry: false };
        }
        try {
            blob = await encoder.toFlac(file);
        } catch (e) {
            return { error: e.message, retry: false };
        }
        try {
            const r = await post(cfg.uploadUrl, blob, {
                'Content-Type': 'application/octet-stream',
                'X-Original-Name': encodeURIComponent(file.name),
                'X-Location-Id': String(locationId),
            });
            if (r.status === 201) return 'sent';
            if (r.status === 409) return 'skipped';
            if (r.status === 507) return 'nospace';
            return { error: r.data.error || `${T.server_error} (${r.status})`, retry: r.status === 429 || r.status >= 500 };
        } catch (e) {
            return { error: T.no_connection, retry: true };
        }
    }

    async function knownNames(names) {
        const known = new Set();
        for (let i = 0; i < names.length; i += 500) {
            const r = await post(cfg.knownUrl, JSON.stringify({ names: names.slice(i, i + 500) }),
                { 'Content-Type': 'application/json' });
            (r.data.known || []).forEach((n) => known.add(n));
        }
        return known;
    }

    async function upload() {
        const locationId = activeId, all = files.filter((f) => hasDate(f.name));
        const n = { sent: 0, skipped: 0, failed: 0 };
        running = true; stopped = outOfSpace = false;
        lock(true);
        show('upload-progress', true); show('upload-result', false); show('upload-errors', false);
        el('upload-errors').replaceChildren();
        el('progress-text').textContent = T.checking;
        const progress = () => {
            el('progress-bar').style.width = 100 * (n.sent + n.skipped + n.failed) / all.length + '%';
            el('progress-counts').textContent = `${n.sent + n.skipped + n.failed} / ${all.length} · ${T.sent}: ${n.sent}` +
                ` · ${T.skipped}: ${n.skipped} · ${T.failed}: ${n.failed}`;
        };
        progress();

        let todo = all;
        try {       // skipping what the server has makes a stopped run resumable
            const known = await knownNames(all.map((f) => f.name));
            todo = all.filter((f) => !known.has(f.name));
            n.skipped = all.length - todo.length;
        } catch (e) { /* the upload itself rejects duplicates */ }
        progress();

        encoder = PamFlac.createPool(WORKERS);
        el('progress-text').textContent = T.converting;
        for (let pass = 0; pass <= RETRIES && todo.length && !stopped; pass++) {
            const again = [];
            if (pass) {
                el('progress-text').textContent = `${T.retrying}: ${todo.length}`;
                await new Promise((r) => setTimeout(r, 5000 * pass));
            }
            let next = 0;
            const lane = async () => {
                while (!stopped && next < todo.length) {
                    const file = todo[next++];
                    const res = await sendOne(file, locationId);
                    if (res === 'nospace') { stopped = outOfSpace = true; }
                    else if (typeof res === 'string') n[res]++;
                    else if (res.retry && pass < RETRIES) again.push(file);
                    else {
                        n.failed++;
                        console.error('[audio-upload]', file.name, res.error);
                        if (n.failed <= MAX_ERRORS) el('upload-errors').append(fileRow(file.name, res.error));
                    }
                    progress();
                }
            };
            await Promise.all(Array.from({ length: PARALLEL }, lane));
            todo = again;
        }

        encoder.close();
        running = false;
        lock(false);
        show('upload-progress', false);
        show('upload-errors', n.failed > 0);
        const ok = !stopped && !n.failed;
        el('upload-result').className = 'alert py-2 px-3 small mt-2 ' + (ok ? 'alert-success' : 'alert-warning');
        el('upload-result').textContent = (outOfSpace ? T.nospace : stopped ? T.stopped : n.failed ? T.with_errors
            : n.sent ? T.done : T.nothing_new) +
            ` ${T.sent}: ${n.sent}, ${T.skipped}: ${n.skipped}, ${T.failed}: ${n.failed}.`;
        show('upload-result', true);
        checkReady();
    }
    function lock(on) {     // the running upload keeps its location and files
        $('#institution-select, #location-select, #file-input, #folder-input, #clear-files-btn').prop('disabled', on);
        el('stop-btn').disabled = !on;
        checkReady();
    }
    $('#upload-btn').on('click', upload);
    $('#stop-btn').on('click', function () { stopped = true; this.disabled = true; });
    window.addEventListener('beforeunload', (e) => { if (running) { e.preventDefault(); e.returnValue = ''; } });
});
