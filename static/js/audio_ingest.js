// SPDX-License-Identifier: AGPL-3.0-only
// Admin page: convert recordings to FLAC in the browser, upload them to the
// server queue, show the queue. Uses PamFlac (flac_encode.js).
(function () {
    'use strict';
    const root = document.getElementById('audio-ingest');
    if (!root) return;
    const URLS = {upload: root.dataset.uploadUrl, known: root.dataset.knownUrl,
                  queue: root.dataset.queueUrl, settings: root.dataset.settingsUrl,
                  retry: root.dataset.retryUrl};
    const CSRF = document.getElementById('csrf_token').value;
    const PARALLEL = 2;
    const $ = (id) => document.getElementById(id);
    const T = JSON.parse(root.dataset.text || '{}');

    let files = [], running = false, stopped = false, settingsDirty = false;
    const stats = {total: 0, done: 0, skipped: 0, failed: 0};

    function say(el, text, cls) { el.textContent = text; el.className = cls || ''; }
    function fmtMb(b) { return (b / 1048576).toFixed(1); }

    function readDateFromName(name) { return /_\d{8}_\d{6}[A-Za-z]?\.[A-Za-z0-9]+$/.test(name); }

    function setFiles(list) {
        files = Array.from(list).filter((f) => /\.(wav|flac)$/i.test(f.name))
            .sort((a, b) => a.name.localeCompare(b.name));
        const bad = files.filter((f) => !readDateFromName(f.name)).length;
        say($('pick-info'), files.length ? (T.picked + ': ' + files.length +
            (bad ? ' (' + T.badname + ': ' + bad + ')' : '')) : T.none);
        $('start-btn').disabled = !files.length || running;
    }

    function addRow(name) {
        const tr = document.createElement('tr');
        tr.innerHTML = '<td></td><td></td>';
        tr.children[0].textContent = name;
        const body = $('file-rows');
        body.insertBefore(tr, body.firstChild);
        while (body.children.length > 150) body.removeChild(body.lastChild);
        return tr.children[1];
    }

    function refreshStats() {
        say($('run-stats'), T.progress + ': ' + (stats.done + stats.skipped + stats.failed) + ' / ' + stats.total +
            ' · ' + T.sent + ': ' + stats.done + ' · ' + T.skipped + ': ' + stats.skipped +
            ' · ' + T.failed + ': ' + stats.failed);
    }

    async function post(url, body, headers) {
        const r = await fetch(url, {method: 'POST', credentials: 'same-origin', body: body,
            headers: Object.assign({'X-CSRFToken': CSRF}, headers || {})});
        let data = {};
        try { data = await r.json(); } catch (e) { /* not JSON */ }
        return {status: r.status, data: data};
    }

    async function processOne(file, locationId) {
        const cell = addRow(file.name);
        if (!readDateFromName(file.name)) { stats.failed++; say(cell, T.badname, 'err'); return; }
        try {
            say(cell, T.converting + ' 0%');
            const blob = await PamFlac.toFlac(file, (p) => { cell.textContent = T.converting + ' ' + Math.round(p * 100) + '%'; });
            say(cell, T.sending + ' ' + fmtMb(blob.size) + ' MB');
            const res = await post(URLS.upload, blob, {
                'Content-Type': 'application/octet-stream',
                'X-Original-Name': encodeURIComponent(file.name),
                'X-Location-Id': String(locationId)});
            if (res.status === 201) { stats.done++; say(cell, '✓ ' + T.queued, 'ok'); }
            else if (res.status === 409) { stats.skipped++; say(cell, T.duplicate); }
            else if (res.status === 507) { stopped = true; stats.failed++; say(cell, '✗ ' + T.nospace, 'err'); }
            else { stats.failed++; say(cell, '✗ ' + (res.data.error || res.status), 'err'); }
        } catch (e) {
            stats.failed++; say(cell, '✗ ' + e.message, 'err');
        }
        refreshStats();
    }

    async function start() {
        const locationId = $('location-select').value;
        if (!locationId) { say($('run-stats'), T.pick_location, 'err'); return; }
        running = true; stopped = false;
        $('start-btn').disabled = true; $('stop-btn').disabled = false;
        stats.total = files.length; stats.done = stats.skipped = stats.failed = 0;
        $('file-rows').innerHTML = '';
        let todo = files.slice();
        try {   // skip what the server already has: makes a stopped run resumable
            const known = new Set();
            for (let i = 0; i < files.length; i += 500) {
                const r = await post(URLS.known, JSON.stringify({names: files.slice(i, i + 500).map((f) => f.name)}),
                    {'Content-Type': 'application/json'});
                (r.data.known || []).forEach((n) => known.add(n));
            }
            stats.skipped = known.size;
            todo = files.filter((f) => !known.has(f.name));
        } catch (e) { /* the upload itself rejects duplicates */ }
        refreshStats();
        let next = 0;
        async function lane() {
            while (!stopped && next < todo.length) { await processOne(todo[next++], locationId); }
        }
        await Promise.all(Array.from({length: PARALLEL}, lane));
        running = false;
        $('stop-btn').disabled = true; $('start-btn').disabled = !files.length;
        refreshStats();
        loadQueue();
    }

    function renderQueue(d) {
        const c = d.counts || {};
        say($('queue-counts'), ['queued', 'processing', 'done', 'failed'].map((k) => T['st_' + k] + ': ' + (c[k] || 0)).join(' · '));
        const s = d.settings || {};
        say($('space-info'), T.free + ': ' + d.free_gb + ' GB (' + T.limit + ': ' + s.audio_min_free_gb + ' GB)',
            d.free_gb < s.audio_min_free_gb ? 'err' : '');
        if (!settingsDirty) {       // the 10 s poll must not wipe what is being typed
            $('set-free').value = s.audio_min_free_gb; $('set-below').value = s.audio_below_threshold_percent;
            $('set-days').value = s.audio_keep_days;
        }
        const body = $('queue-rows'); body.innerHTML = '';
        (d.rows || []).forEach((r) => {
            const tr = document.createElement('tr');
            [r.original_name, r.location_name || '', T['st_' + r.status] || r.status,
             r.status === 'done' ? (r.detections_stored + (r.detections_below_stored ? ' (+' + r.detections_below_stored + ')' : '')) : (r.error || ''),
             ''].forEach((t) => { const td = document.createElement('td'); td.textContent = t; tr.appendChild(td); });
            if (r.status === 'failed') {
                const b = document.createElement('button'); b.className = 'btn btn-sm btn-secondary'; b.textContent = T.retry;
                b.onclick = async () => { await post(URLS.retry.replace('/0/', '/' + r.id + '/'), '{}', {'Content-Type': 'application/json'}); loadQueue(); };
                tr.lastChild.appendChild(b);
            }
            body.appendChild(tr);
        });
    }

    async function loadQueue() {
        try {
            const r = await fetch(URLS.queue, {credentials: 'same-origin'});
            if (r.ok) renderQueue(await r.json());
            else say($('queue-counts'), (await r.json()).error || r.status, 'err');
        } catch (e) { /* next poll */ }
    }

    $('pick-files').addEventListener('change', (e) => setFiles(e.target.files));
    $('pick-folder').addEventListener('change', (e) => setFiles(e.target.files));
    $('start-btn').addEventListener('click', start);
    $('stop-btn').addEventListener('click', () => { stopped = true; $('stop-btn').disabled = true; });
    $('settings-form').addEventListener('input', () => { settingsDirty = true; });
    $('settings-form').addEventListener('submit', async (e) => {
        e.preventDefault();
        const r = await post(URLS.settings, JSON.stringify({
            audio_min_free_gb: $('set-free').value, audio_below_threshold_percent: $('set-below').value,
            audio_keep_days: $('set-days').value}), {'Content-Type': 'application/json'});
        if (r.status === 200) settingsDirty = false;
        say($('settings-msg'), r.status === 200 ? T.saved : (r.data.error || r.status), r.status === 200 ? 'ok' : 'err');
        loadQueue();
    });
    loadQueue();
    setInterval(loadQueue, 10000);
})();
