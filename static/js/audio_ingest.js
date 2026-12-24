// SPDX-License-Identifier: AGPL-3.0-only
// Admin page of server-side audio processing: the queue and the storage settings.
// Uploading lives on its own page (audio_upload.js).
(function () {
    'use strict';
    const root = document.getElementById('audio-ingest');
    if (!root) return;
    const URLS = {queue: root.dataset.queueUrl, settings: root.dataset.settingsUrl,
                  retry: root.dataset.retryUrl};
    const CSRF = document.getElementById('csrf_token').value;
    const $ = (id) => document.getElementById(id);
    const T = JSON.parse(root.dataset.text || '{}');

    let settingsDirty = false;

    function say(el, text, cls) { el.textContent = text; el.className = cls || ''; }

    async function post(url, body, headers) {
        const r = await fetch(url, {method: 'POST', credentials: 'same-origin', body: body,
            headers: Object.assign({'X-CSRFToken': CSRF}, headers || {})});
        let data = {};
        try { data = await r.json(); } catch (e) { /* not JSON */ }
        return {status: r.status, data: data};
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
