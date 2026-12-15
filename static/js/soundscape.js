/* SPDX-License-Identifier: AGPL-3.0-only */
/* PAM soundscape page (Beta): scope + dates + map toggles + frequency/hour ranges -> charts. */
(function () {
    const cfg = window.SOUNDSCAPE_CONFIG;
    const t = cfg.i18n;
    const $inst = $('#institution-select');
    const el = id => document.getElementById(id);
    const state = { locations: [], on: new Set(), fTop: 12000, values: {}, loaded: false };
    let map, markers = {}, linesChart, seriesChart, timer;

    // ---------- helpers
    const fmtHz = hz => hz >= 1000 ? (hz / 1000).toFixed(hz % 1000 ? 2 : 0).replace(/\.?0+$/, '') + ' ' + t.khz
        : Math.round(hz) + ' ' + t.hz;
    function viridis(x) {
        // compact viridis approximation (x in 0..1)
        const c = [[68, 1, 84], [59, 82, 139], [33, 145, 140], [94, 201, 98], [253, 231, 37]];
        x = Math.min(1, Math.max(0, x)) * (c.length - 1);
        const i = Math.min(c.length - 2, Math.floor(x)), f = x - i;
        return c[i].map((v, k) => Math.round(v + f * (c[i + 1][k] - v)));
    }
    const rgb = a => `rgb(${a[0]},${a[1]},${a[2]})`;
    function quantile(arr, q) {
        const s = arr.filter(v => v !== null && isFinite(v)).sort((a, b) => a - b);
        if (!s.length) return null;
        return s[Math.min(s.length - 1, Math.max(0, Math.round(q * (s.length - 1))))];
    }
    function legend(node, lo, hi, unit) {
        if (lo === null) { node.textContent = ''; return; }
        const stops = [0, 0.25, 0.5, 0.75, 1].map(x => rgb(viridis(x))).join(',');
        node.innerHTML = `<span>${lo.toFixed(2)}</span><i style="background:linear-gradient(90deg,${stops})"></i><span>${hi.toFixed(2)} ${unit || ''}</span>`;
    }

    // ---------- range sliders
    function dualRange(rootId, fmt, onChange) {
        const root = el(rootId), lo = root.querySelector('.ss-range__lo'), hi = root.querySelector('.ss-range__hi');
        const out = root.querySelector('.ss-range__value');
        function sync(e) {
            if (+lo.value > +hi.value) { if (e && e.target === lo) lo.value = hi.value; else hi.value = lo.value; }
            out.textContent = fmt(+lo.value) + ' – ' + fmt(+hi.value);
        }
        lo.addEventListener('input', sync); hi.addEventListener('input', sync);
        let touched = false;
        hi.addEventListener('change', () => { touched = true; });
        lo.addEventListener('change', onChange); hi.addEventListener('change', onChange);
        sync();
        return {
            get: () => [+lo.value, +hi.value],
            // defaultHi: where the upper handle sits until the user moves it (the slider still reaches max)
            setMax(max, defaultHi) {
                lo.max = hi.max = max;
                if (!touched && defaultHi != null) hi.value = Math.min(defaultHi, max);
                else if (+hi.value > max) hi.value = max;
                if (+lo.value > max) lo.value = 0;
                sync();
            },
        };
    }
    const freq = dualRange('freq-range', fmtHz, schedule);
    const hours = dualRange('hour-range', h => String(h).padStart(2, '0') + ':00', schedule);

    // ---------- params
    function baseParams() {
        const p = new URLSearchParams();
        window.pamDashboardScope.appendParams(p, $inst.val() || []);
        if (el('start-date').value && el('end-date').value) {
            p.set('start_date', el('start-date').value);
            p.set('end_date', el('end-date').value);
        }
        return p;
    }
    function fullParams() {
        const p = baseParams();
        p.set('loc', [...state.on].join(',') || '0');
        p.set('index', el('index-select').value);
        const [flo, fhi] = freq.get(), [hlo, hhi] = hours.get();
        p.set('f_lo', flo); p.set('f_hi', fhi); p.set('h_lo', hlo); p.set('h_hi', hhi);
        return p;
    }
    const getJSON = (path, p) => fetch(`${cfg.api}/${path}?${p}`, { credentials: 'same-origin' })
        .then(r => r.json().then(j => (r.ok ? j : Promise.reject(j))));

    // ---------- map
    function initMap() {
        map = L.map('ss-map', { preferCanvas: true }).setView([49.0, 31.0], 6);
        L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
            maxZoom: 18, attribution: '&copy; OpenStreetMap',
        }).addTo(map);
    }
    function drawMarkers() {
        Object.values(markers).forEach(m => m.remove());
        markers = {};
        const vals = Object.values(state.values).map(v => v.value);
        const lo = quantile(vals, 0.02), hi = quantile(vals, 0.98);
        const bounds = [];
        for (const loc of state.locations) {
            if (loc.lat == null || loc.lon == null) continue;
            const on = state.on.has(loc.id);
            const v = state.values[loc.id];
            const fill = on && v && lo !== null ? rgb(viridis((v.value - lo) / ((hi - lo) || 1))) : '#bbb';
            const m = L.circleMarker([loc.lat, loc.lon], {
                radius: on ? 7 : 5, color: on ? '#222' : '#888', weight: on ? 1.5 : 1,
                fillColor: fill, fillOpacity: on ? 0.95 : 0.5,
            }).addTo(map);
            const bio = loc.biotopes.length ? `<br>${loc.biotopes.join(', ')}` : '';
            const val = v ? `<br><b>${v.value}</b>` : '';
            m.bindTooltip(`${loc.name}${bio}<br>${loc.first} – ${loc.last}, ${loc.n_rec} ${t.recordings}<br>≤ ${fmtHz(loc.f_max)}${val}`);
            m.on('click', () => { on ? state.on.delete(loc.id) : state.on.add(loc.id); afterToggle(); });
            markers[loc.id] = m;
            bounds.push([loc.lat, loc.lon]);
        }
        legend(el('map-legend'), lo, hi, '');
        return bounds;
    }
    function afterToggle() {
        el('loc-count').textContent = `(${state.on.size} ${t.of} ${state.locations.length})`;
        updateFreqMax();
        drawMarkers();
        fillStripSelect();
        schedule();
    }
    function updateFreqMax() {
        const on = state.locations.filter(l => state.on.has(l.id));
        const top = Math.max(0, ...on.map(l => l.f_max));
        if (top) freq.setMax(top, cfg.defaultFHi);
    }

    // ---------- scope
    function loadScope(first) {
        return getJSON('scope', baseParams()).then(d => {
            if (first) {
                window.pamDashboardScope.refresh($inst, d.institutions, d.ecoregions, []);
                el('start-date').value = d.default_start;
                el('end-date').value = d.default_end;
            }
            state.locations = d.locations;
            state.on = new Set(d.locations.map(l => l.id));
            const bounds = drawMarkers();
            if (bounds.length) map.fitBounds(bounds, { padding: [20, 20], maxZoom: 12 });
            afterToggle();
        }).catch(() => { el('loc-count').textContent = t.error; });
    }

    // ---------- charts
    function schedule() { clearTimeout(timer); timer = setTimeout(refresh, 250); }
    function refresh() {
        const p = fullParams();
        getJSON('summary', p).then(drawSummary).catch(() => drawSummary({ empty: true }));
        getJSON('series', p).then(drawSeries).catch(e => drawSeries({ points: [], error: e && e.error }));
        loadStrip();
    }

    function drawSummary(d) {
        const cv = el('diel-canvas'), ctx = cv.getContext('2d');
        // draw at the card's real size (sharp text whatever the card width), in CSS pixels
        const dpr = window.devicePixelRatio || 1, cssW = cv.clientWidth || 720;
        const cssH = Math.max(240, Math.round(cssW * 0.5));
        cv.width = Math.round(cssW * dpr); cv.height = Math.round(cssH * dpr);
        cv.style.height = cssH + 'px';
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, cssW, cssH);
        state.values = d.locations || {};
        drawMarkers();
        if (d.empty || !d.diel || !d.diel.length || !d.diel[0].length) {
            ctx.fillStyle = '#666'; ctx.font = '14px sans-serif';
            ctx.fillText(t.noData, 20, 40);
            legend(el('diel-legend'), null);
            if (linesChart) { linesChart.data.datasets.forEach(s => s.data = []); linesChart.update(); }
            return;
        }
        const rows = d.diel, nb = rows[0].length;
        const flat = rows.flat();
        const lo = quantile(flat, 0.02), hi = quantile(flat, 0.98);
        // margins keep the top frequency label and the last hour label inside the canvas
        const padL = 52, padR = 14, padT = 10, padB = 22, w = cssW - padL - padR, h = cssH - padB - padT;
        const cw = w / 24, ch = h / nb;
        for (let hr = 0; hr < 24; hr++) {
            for (let b = 0; b < nb; b++) {
                const v = rows[hr][b];
                ctx.fillStyle = v === null ? '#eee' : rgb(viridis((v - lo) / ((hi - lo) || 1)));
                ctx.fillRect(padL + hr * cw, padT + h - (b + 1) * ch, Math.ceil(cw), Math.ceil(ch));
            }
        }
        // axes
        ctx.fillStyle = '#333'; ctx.font = '12px sans-serif'; ctx.textAlign = 'center';
        for (let hr = 0; hr <= 24; hr += 3) ctx.fillText(String(hr).padStart(2, '0'), padL + hr * cw, cssH - 6);
        ctx.textAlign = 'right';
        const f0 = d.band_from * d.band_hz, f1 = (d.band_to + 1) * d.band_hz;
        for (let i = 0; i <= 4; i++) {
            const f = f0 + (f1 - f0) * i / 4;
            ctx.fillText(fmtHz(f), padL - 4, padT + h - h * i / 4 + 4);
        }
        // hour range shading
        const [hlo, hhi] = hours.get();
        if (!(hlo === 0 && hhi === 24)) {
            ctx.fillStyle = 'rgba(255,255,255,0.55)';
            for (let hr = 0; hr < 24; hr++) {
                const inside = hlo < hhi ? hr >= hlo && hr < hhi : hr >= hlo || hr < hhi;
                if (!inside) ctx.fillRect(padL + hr * cw, padT, Math.ceil(cw), h);
            }
        }
        const unit = el('index-select').selectedOptions[0].textContent.match(/\(([^)]+)\)\s*$/);
        legend(el('diel-legend'), lo, hi, unit ? unit[1] : '');
        cv.onmousemove = ev => {
            const r = cv.getBoundingClientRect();
            const x = (ev.clientX - r.left) * cssW / r.width, y = (ev.clientY - r.top) * cssH / r.height;
            const hr = Math.floor((x - padL) / cw), b = Math.floor((padT + h - y) / ch);
            const tip = el('diel-tip');
            if (hr < 0 || hr > 23 || b < 0 || b >= nb) { tip.hidden = true; return; }
            const v = rows[hr][b];
            tip.hidden = false;
            tip.style.left = (ev.clientX - r.left + 12) + 'px';
            tip.style.top = (ev.clientY - r.top + 12) + 'px';
            tip.textContent = `${String(hr).padStart(2, '0')}:00, ${fmtHz((d.band_from + b) * d.band_hz)}–${fmtHz((d.band_from + b + 1) * d.band_hz)}: ${v === null ? '—' : v} (n=${d.hour_n[hr]})`;
        };
        cv.onmouseleave = () => { el('diel-tip').hidden = true; };
        drawLines(d.lines);
    }

    function drawLines(L_) {
        const labels = [...Array(24).keys()].map(h => String(h).padStart(2, '0'));
        const sets = [
            { label: t.level, data: L_.level, yAxisID: 'y', borderColor: '#3b528b' },
            { label: t.ndsi, data: L_.ndsi, yAxisID: 'y1', borderColor: '#21918c' },
            { label: t.adi, data: L_.adi, yAxisID: 'y1', borderColor: '#e08214' },
            { label: t.act, data: L_.act, yAxisID: 'y1', borderColor: '#b2182b' },
        ].map(s => Object.assign(s, { tension: 0.25, pointRadius: 2, spanGaps: false, fill: false }));
        if (!linesChart) {
            linesChart = new Chart(el('lines-chart'), {
                type: 'line', data: { labels, datasets: sets },
                options: {
                    animation: false, interaction: { mode: 'index', intersect: false },
                    scales: { y: { position: 'left', title: { display: true, text: 'dB' } },
                              y1: { position: 'right', min: -1, max: 1, grid: { drawOnChartArea: false } } },
                },
            });
        } else {
            linesChart.data.datasets.forEach((s, i) => { s.data = sets[i].data; });
            linesChart.update();
        }
    }

    function drawSeries(d) {
        const note = el('series-note');
        note.textContent = d.error === 'too_many_rows' ? t.tooMany : t.seriesNote;
        // one label per calendar day between the first and last point, null where nothing was recorded
        const byDay = new Map((d.points || []).map(p => [p.day, p]));
        const labels = [], values = [], counts = [];
        if (byDay.size) {
            const days = [...byDay.keys()].sort();
            for (let x = new Date(days[0] + 'T00:00:00Z'), end = new Date(days[days.length - 1] + 'T00:00:00Z');
                 x <= end; x.setUTCDate(x.getUTCDate() + 1)) {
                const key = x.toISOString().slice(0, 10), p = byDay.get(key);
                labels.push(key); values.push(p ? p.value : null); counts.push(p ? p.n : 0);
            }
        }
        const label = el('index-select').selectedOptions[0].textContent;
        if (!seriesChart) {
            seriesChart = new Chart(el('series-chart'), {
                type: 'line',
                data: { labels: [], datasets: [{ label, data: [], borderColor: '#3b528b', backgroundColor: '#3b528b',
                                                 pointRadius: 1.5, borderWidth: 1, tension: 0, spanGaps: false }] },
                options: {
                    animation: false,
                    scales: { x: { ticks: { maxTicksLimit: 10 } } },
                    plugins: { tooltip: { callbacks: { afterLabel: c => `n=${seriesChart.$counts[c.dataIndex]}` } } },
                },
            });
        }
        seriesChart.$counts = counts;
        seriesChart.data.labels = labels;
        seriesChart.data.datasets[0].data = values;
        seriesChart.data.datasets[0].label = label;
        seriesChart.update();
    }

    // ---------- false-colour strip
    function fillStripSelect() {
        const sel = el('strip-loc'), cur = +sel.value;
        sel.replaceChildren();
        for (const l of state.locations.filter(l => state.on.has(l.id))) sel.append(new Option(l.name, l.id));
        if ([...sel.options].some(o => +o.value === cur)) sel.value = cur;
    }
    function loadStrip() {
        const loc = el('strip-loc').value;
        const cv = el('strip-canvas');
        if (!loc) { cv.height = 10; return; }
        const p = fullParams();
        p.set('strip_loc', loc);
        if (el('strip-start').value) p.set('strip_start', el('strip-start').value);
        getJSON('strip', p).then(d => drawStrip(d)).catch(() => { cv.height = 10; });
    }
    function drawStrip(d) {
        const cv = el('strip-canvas'), ctx = cv.getContext('2d');
        const days = d.days || [];
        if (!days.length) { cv.height = 30; ctx.clearRect(0, 0, cv.width, cv.height); ctx.fillText(t.noData, 10, 20); return; }
        const [flo, fhi] = freq.get();
        const b0 = Math.floor(flo / d.band_hz), b1 = Math.max(b0 + 1, Math.ceil(fhi / d.band_hz));
        const nb = Math.min(b1, d.max_band) - b0;
        const rowH = Math.max(24, Math.min(96, nb));
        const labelW = 80, W = cv.width - labelW;
        cv.height = days.length * (rowH + 2);
        ctx.fillStyle = '#000'; ctx.fillRect(0, 0, cv.width, cv.height);
        days.forEach((day, di) => {
            const y0 = di * (rowH + 2);
            ctx.fillStyle = '#fff'; ctx.fillRect(0, y0, labelW, rowH);
            ctx.fillStyle = '#333'; ctx.font = '11px sans-serif'; ctx.textAlign = 'left';
            ctx.fillText(day.day, 4, y0 + rowH / 2 + 4);
            const img = ctx.createImageData(1, rowH);
            day.minutes.forEach((m, ri) => {
                const x0 = labelW + Math.floor(m / 1440 * W);
                const x1 = labelW + Math.ceil((m + Math.max(1, day.seconds[ri] / 60)) / 1440 * W);
                for (let py = 0; py < rowH; py++) {
                    const b = b0 + Math.floor((rowH - 1 - py) / rowH * nb);
                    const k = (ri * day.width + b) * 3;
                    const ok = b < day.width && day.rgb[k] !== 255;
                    img.data[py * 4] = ok ? day.rgb[k] : 0;
                    img.data[py * 4 + 1] = ok ? day.rgb[k + 1] : 0;
                    img.data[py * 4 + 2] = ok ? day.rgb[k + 2] : 0;
                    img.data[py * 4 + 3] = 255;
                }
                for (let x = x0; x < Math.max(x0 + 1, x1); x++) ctx.putImageData(img, x, y0);
            });
        });
    }

    // ---------- wiring
    $inst.select2({ placeholder: t.placeholder, allowClear: true, width: '100%' });
    $inst.on('change', () => loadScope(false));
    ['start-date', 'end-date', 'index-select'].forEach(id => el(id).addEventListener('change', schedule));
    el('strip-loc').addEventListener('change', loadStrip);
    el('strip-start').addEventListener('change', loadStrip);
    el('loc-all').addEventListener('click', () => { state.on = new Set(state.locations.map(l => l.id)); afterToggle(); });
    el('loc-none').addEventListener('click', () => { state.on.clear(); afterToggle(); });
    initMap();
    loadScope(true);
})();
