// SPDX-License-Identifier: AGPL-3.0-only
// Deployment photos of service visits: thumbnail strips, a lightbox, and
// uploads shrunk in the browser first (a field signal is weak; the server
// re-encodes anyway and drops EXIF).
// Separate copies live in shared-ct and shared-pam (the submodules never share
// files); they may diverge. Used by manage-locations and the service plans.
(function () {
    'use strict';
    if (window.VisitPhotos) return;

    const MAX_SIDE = 2048;
    // Drawn, not an emoji: emoji fonts differ between phones and some show a box.
    const CAMERA_SVG = '<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" ' +
        'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
        '<path d="M4 7h3l2-3h6l2 3h3a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V8a1 1 0 0 1 1-1z"/>' +
        '<circle cx="12" cy="13" r="4"/></svg>';
    const QUALITY = 0.85;

    const CSS = `
.vp-strip { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
.vp-thumb { position: relative; display: inline-block; line-height: 0; }
.vp-thumb button.vp-open { padding: 0; border: 1px solid #ced4da; border-radius: 3px;
    background: #f8f9fa; cursor: zoom-in; line-height: 0; }
.vp-thumb img { width: 56px; height: 56px; object-fit: cover; border-radius: 2px; }
.vp-strip-mini .vp-thumb img { width: 34px; height: 34px; }
.vp-row { display: flex; align-items: center; gap: 6px; margin: 6px 0 2px; font-size: 13px; color: #6c757d; }
.vp-row .vp-strip { margin-top: 0; }
.vp-thumb button.vp-del { position: absolute; top: -6px; right: -6px; width: 18px; height: 18px;
    border: 0; border-radius: 50%; background: #dc3545; color: #fff; font-size: 11px;
    line-height: 18px; padding: 0; cursor: pointer; }
.vp-pending { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
.vp-pending img { width: 48px; height: 48px; object-fit: cover; border-radius: 2px; opacity: .85;
    border: 1px dashed #6c757d; }
.vp-box { position: fixed; inset: 0; z-index: 3000; background: rgba(0,0,0,.88);
    display: flex; align-items: center; justify-content: center; }
.vp-box img { max-width: 94vw; max-height: 86vh; object-fit: contain; box-shadow: 0 0 24px #000; }
.vp-box .vp-cap { position: absolute; bottom: 12px; left: 0; right: 0; text-align: center;
    color: #eee; font-size: 14px; }
.vp-box button { position: absolute; background: rgba(255,255,255,.15); color: #fff; border: 0;
    border-radius: 50%; width: 44px; height: 44px; font-size: 22px; cursor: pointer; }
.vp-box button:hover { background: rgba(255,255,255,.3); }
.vp-box .vp-close { top: 12px; right: 12px; }
.vp-box .vp-prev { left: 12px; top: 50%; transform: translateY(-50%); }
.vp-box .vp-next { right: 12px; top: 50%; transform: translateY(-50%); }`;

    function injectCss() {
        if (document.getElementById('vp-style')) return;
        const st = document.createElement('style');
        st.id = 'vp-style';
        st.textContent = CSS;
        document.head.appendChild(st);
    }

    const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g,
        c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

    // HTML of a strip. photos: [{id, thumb, full, date?}].
    // opts: {deletable: bool, mini: bool, label: str (aria), delLabel: str}
    function strip(photos, opts) {
        opts = opts || {};
        if (!photos || !photos.length) return '';
        const items = photos.map((p, i) => `
            <span class="vp-thumb" data-photo-id="${esc(p.id)}">
                <button type="button" class="vp-open" data-index="${i}"
                    title="${esc(p.date || opts.label || '')}" aria-label="${esc(opts.label || '')} ${i + 1}">
                    <img src="${esc(p.thumb)}" alt="" loading="lazy" data-full="${esc(p.full)}"
                         data-date="${esc(p.date || '')}">
                </button>
                ${opts.deletable ? `<button type="button" class="vp-del" data-photo-id="${esc(p.id)}"
                    title="${esc(opts.delLabel || '')}" aria-label="${esc(opts.delLabel || '')}">✕</button>` : ''}
            </span>`).join('');
        return `<div class="vp-strip${opts.mini ? ' vp-strip-mini' : ''}">${items}</div>`;
    }

    // ── lightbox ────────────────────────────────────────────────────────
    let box = null, list = [], pos = 0;
    function show() {
        const p = list[pos];
        box.querySelector('img').src = p.full;
        box.querySelector('.vp-cap').textContent =
            (p.date ? p.date + ' · ' : '') + (pos + 1) + ' / ' + list.length;
        box.querySelector('.vp-prev').style.display = list.length > 1 ? '' : 'none';
        box.querySelector('.vp-next').style.display = list.length > 1 ? '' : 'none';
    }
    function close() {
        if (!box) return;
        box.remove(); box = null;
        document.removeEventListener('keydown', onKey, true);
    }
    function step(d) { pos = (pos + d + list.length) % list.length; show(); }
    function onKey(e) {
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); }
        else if (e.key === 'ArrowLeft') { e.preventDefault(); e.stopPropagation(); step(-1); }
        else if (e.key === 'ArrowRight') { e.preventDefault(); e.stopPropagation(); step(1); }
    }
    function open(photos, index) {
        injectCss();
        close();
        list = photos; pos = index || 0;
        box = document.createElement('div');
        box.className = 'vp-box';
        box.setAttribute('role', 'dialog');
        box.innerHTML = `<img alt=""><div class="vp-cap"></div>
            <button type="button" class="vp-prev" aria-label="&lt;">‹</button>
            <button type="button" class="vp-next" aria-label="&gt;">›</button>
            <button type="button" class="vp-close" aria-label="✕">✕</button>`;
        box.addEventListener('click', e => {
            if (e.target.closest('.vp-prev')) step(-1);
            else if (e.target.closest('.vp-next')) step(1);
            else if (e.target === box || e.target.closest('.vp-close')) close();
        });
        // Swipe on phones.
        let x0 = null;
        box.addEventListener('touchstart', e => { x0 = e.touches[0].clientX; }, { passive: true });
        box.addEventListener('touchend', e => {
            if (x0 === null) return;
            const dx = e.changedTouches[0].clientX - x0;
            if (Math.abs(dx) > 40) step(dx < 0 ? 1 : -1);
            x0 = null;
        });
        document.body.appendChild(box);
        document.addEventListener('keydown', onKey, true);
        show();
    }

    // A click on any thumbnail opens its own strip in the lightbox.
    document.addEventListener('click', e => {
        const btn = e.target.closest('.vp-strip .vp-open');
        if (!btn) return;
        e.preventDefault();
        e.stopPropagation();
        const stripEl = btn.closest('.vp-strip');
        const photos = Array.from(stripEl.querySelectorAll('img')).map(img =>
            ({ full: img.dataset.full, date: img.dataset.date }));
        open(photos, Number(btn.dataset.index) || 0);
    }, true);

    // ── uploads ─────────────────────────────────────────────────────────
    // Shrink to MAX_SIDE JPEG in the browser; on any failure send the original.
    async function prepare(file) {
        if (!file || !/^image\//.test(file.type) || !window.createImageBitmap) return file;
        try {
            const bmp = await createImageBitmap(file, { imageOrientation: 'from-image' });
            const scale = Math.min(1, MAX_SIDE / Math.max(bmp.width, bmp.height));
            if (scale === 1 && file.size < 1.5 * 1024 * 1024) { bmp.close && bmp.close(); return file; }
            const canvas = document.createElement('canvas');
            canvas.width = Math.round(bmp.width * scale);
            canvas.height = Math.round(bmp.height * scale);
            canvas.getContext('2d').drawImage(bmp, 0, 0, canvas.width, canvas.height);
            bmp.close && bmp.close();
            const blob = await new Promise(res => canvas.toBlob(res, 'image/jpeg', QUALITY));
            return blob && blob.size < file.size ? blob : file;
        } catch (err) {
            return file;
        }
    }

    // Upload files one by one. Returns {uploaded, errors: [text]}.
    async function uploadAll(url, files, csrf, onProgress) {
        const errors = [];
        let uploaded = 0;
        for (let i = 0; i < files.length; i++) {
            if (onProgress) onProgress(i + 1, files.length);
            const f = files[i];
            try {
                const blob = await prepare(f);
                const fd = new FormData();
                const name = (f.name || 'photo').replace(/\.[^.]+$/, '') + '.jpg';
                fd.append('photo', blob, blob === f ? f.name : name);
                const r = await fetch(url, { method: 'POST', headers: { 'X-CSRFToken': csrf }, body: fd });
                let d = {};
                try { d = await r.json(); } catch (e) { d = {}; }
                if (!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
                uploaded++;
            } catch (err) {
                errors.push((f.name ? f.name + ': ' : '') + err.message);
            }
        }
        return { uploaded, errors };
    }

    async function remove(url, csrf) {
        const r = await fetch(url, { method: 'POST', headers: { 'X-CSRFToken': csrf } });
        let d = {};
        try { d = await r.json(); } catch (e) { d = {}; }
        if (!r.ok) throw new Error(d.error || ('HTTP ' + r.status));
    }

    // Previews of files chosen but not yet sent.
    function previewInto(container, files) {
        container.querySelectorAll('img').forEach(img => URL.revokeObjectURL(img.src));
        container.innerHTML = '';
        Array.from(files || []).forEach(f => {
            if (!/^image\//.test(f.type)) return;
            const img = document.createElement('img');
            img.src = URL.createObjectURL(f);
            img.alt = '';
            img.title = f.name;
            container.appendChild(img);
        });
    }

    // Compact row for a service-plan card: camera mark + tiny thumbnails.
    function planRow(photos, label) {
        if (!photos || !photos.length) return '';
        return `<div class="vp-row" title="${esc(label || '')}">${CAMERA_SVG}` +
            strip(photos, { mini: true, label: label }) + '</div>';
    }

    injectCss();
    window.VisitPhotos = { planRow, strip, open, prepare, uploadAll, remove, previewInto, MAX_SIDE };
})();
