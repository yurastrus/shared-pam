// SPDX-License-Identifier: AGPL-3.0-only
//
// Browser-side segment cutting, shared by the two pages that produce segments
// for verification:
//
//   * pam_sample_upload.html      — a confidence-stratified SAMPLE over a
//     period, for measuring a model's precision;
//   * pam_segment_window.html     — exactly the detections of ONE time window,
//     opened from the co-occurrence map to confirm one co-occurrence.
//
// The two differ only in how the plan is chosen. A plan is a list of dicts as
// produced by pam_segment_sampling.run_stratified_sample / plan_window_segments,
// and everything below operates on that shape, so neither page owns this code.
//
// No Jinja here on purpose: this is a static file, so it cannot carry
// translated strings. Callers pass their own labels / log formatting through
// the option hooks.

(function (global) {
    'use strict';

    const AUDIO_EXT = /\.(wav|flac|mp3)$/i;

    // A recording is identified by its name WITHOUT the audio extension: the
    // database lists most recordings as .wav while the local archive has been
    // converted to .flac. Stems are unique per location in pam_db, so the
    // extension carries no information worth matching on.
    function recordingKey(filename) {
        return String(filename || '').split(/[\\/]/).at(-1).replace(AUDIO_EXT, '').toLowerCase();
    }

// ── audio cutting ────────────────────────────────────────────────────────
// Encode Float32 (or Int16) PCM channels into a 16-bit PCM WAV Blob.
// Floats follow Chromium's int16 convention (negative / 0x8000, positive /
// 0x7FFF), which is how its FLAC decoder hands samples over and how the WAV
// fast path below reads them. Scaling back the same way with rounding makes a
// 16-bit source come back bit for bit, whichever container it was read from
// (pinned by tests/test_pam_flac_cut_identity.py).
function encodeWav(channels, sampleRate) {
    const numCh = channels.length;
    const numFrames = channels[0].length;
    const bytesPerSample = 2;
    const dataSize = numFrames * numCh * bytesPerSample;
    const buffer = new ArrayBuffer(44 + dataSize);
    const view = new DataView(buffer);
    const writeStr = (off, s) => { for (let i = 0; i < s.length; i++) view.setUint8(off + i, s.charCodeAt(i)); };
    writeStr(0, 'RIFF'); view.setUint32(4, 36 + dataSize, true); writeStr(8, 'WAVE');
    writeStr(12, 'fmt '); view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);                       // PCM
    view.setUint16(22, numCh, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * numCh * bytesPerSample, true);
    view.setUint16(32, numCh * bytesPerSample, true);
    view.setUint16(34, 16, true);
    writeStr(36, 'data'); view.setUint32(40, dataSize, true);
    let off = 44;
    for (let i = 0; i < numFrames; i++) {
        for (let c = 0; c < numCh; c++) {
            const f = channels[c][i];
            const s = Math.round(f < 0 ? f * 0x8000 : f * 0x7FFF);
            view.setInt16(off, s > 0x7FFF ? 0x7FFF : (s < -0x8000 ? -0x8000 : s), true);
            off += 2;
        }
    }
    return new Blob([view], { type: 'audio/wav' });
}

// Locate fmt/data chunks in a WAV header (reads only the header bytes).
function parseWavHeader(dv) {
    if (dv.getUint32(0, false) !== 0x52494646 /*RIFF*/) return null;
    let off = 12, fmt = null, dataOffset = null, dataSize = null;
    while (off + 8 <= dv.byteLength) {
        const id = String.fromCharCode(dv.getUint8(off), dv.getUint8(off+1), dv.getUint8(off+2), dv.getUint8(off+3));
        const size = dv.getUint32(off + 4, true);
        if (id === 'fmt ') {
            fmt = {
                audioFormat: dv.getUint16(off + 8, true),
                numChannels: dv.getUint16(off + 10, true),
                sampleRate: dv.getUint32(off + 12, true),
                bitsPerSample: dv.getUint16(off + 22, true),
            };
        } else if (id === 'data') {
            dataOffset = off + 8;
            dataSize = size;
            break;
        }
        off += 8 + size + (size & 1);
    }
    if (!fmt || dataOffset === null) return null;
    return { fmt, dataOffset, dataSize };
}

// Fast path for WAV: byte-slice the requested window without decoding the
// whole file. Returns a WAV Blob or null (unsupported → caller falls back).
async function cutWavByBytes(file, startSec, durSec) {
    const headBuf = await file.slice(0, 65536).arrayBuffer();
    const hdr = parseWavHeader(new DataView(headBuf));
    if (!hdr) return null;
    const { fmt, dataOffset, dataSize } = hdr;
    if (fmt.audioFormat !== 1 || (fmt.bitsPerSample % 8) !== 0) return null; // PCM int only
    const bytesPerFrame = fmt.numChannels * (fmt.bitsPerSample / 8);
    const totalFrames = Math.floor((dataSize || (file.size - dataOffset)) / bytesPerFrame);
    let startFrame = Math.max(0, Math.floor(startSec * fmt.sampleRate));
    if (startFrame >= totalFrames) return null;
    let numFrames = Math.floor(durSec * fmt.sampleRate);
    if (startFrame + numFrames > totalFrames) numFrames = totalFrames - startFrame;
    const byteStart = dataOffset + startFrame * bytesPerFrame;
    const byteEnd = byteStart + numFrames * bytesPerFrame;
    const pcm = await file.slice(byteStart, byteEnd).arrayBuffer();

    // Convert the raw PCM slice → Float32 channels → 16-bit WAV.
    const dv = new DataView(pcm);
    const bps = fmt.bitsPerSample;
    const channels = [];
    for (let c = 0; c < fmt.numChannels; c++) channels.push(new Float32Array(numFrames));
    for (let i = 0; i < numFrames; i++) {
        for (let c = 0; c < fmt.numChannels; c++) {
            const o = (i * fmt.numChannels + c) * (bps / 8);
            let v = 0;
            // Same asymmetric scaling as the decoder path (see encodeWav).
            if (bps === 16) { const x = dv.getInt16(o, true); v = x < 0 ? x / 0x8000 : x / 0x7FFF; }
            else if (bps === 8) { const x = dv.getUint8(o) - 128; v = x < 0 ? x / 128 : x / 127; }
            else if (bps === 24) { const b0 = dv.getUint8(o), b1 = dv.getUint8(o+1), b2 = dv.getUint8(o+2); let x = (b2 << 16) | (b1 << 8) | b0; if (x & 0x800000) x -= 0x1000000; v = x < 0 ? x / 0x800000 : x / 0x7FFFFF; }
            else if (bps === 32) { const x = dv.getInt32(o, true); v = x < 0 ? x / 0x80000000 : x / 0x7FFFFFFF; }
            channels[c][i] = v;
        }
    }
    return encodeWav(channels, fmt.sampleRate);
}

// FLAC STREAMINFO (always the first metadata block): sample rate, channels,
// bits per sample. Skips a leading ID3v2 tag. Returns null if not FLAC.
function parseFlacHeader(dv) {
    let off = 0;
    if (dv.byteLength >= 10 && dv.getUint8(0) === 0x49 && dv.getUint8(1) === 0x44 && dv.getUint8(2) === 0x33) {
        const size = (dv.getUint8(6) << 21) | (dv.getUint8(7) << 14) | (dv.getUint8(8) << 7) | dv.getUint8(9);
        off = 10 + size;
    }
    if (off + 42 > dv.byteLength || dv.getUint32(off, false) !== 0x664C6143 /*fLaC*/) return null;
    if ((dv.getUint8(off + 4) & 0x7F) !== 0) return null;          // not STREAMINFO
    const p = off + 8 + 10;                                        // after block sizes
    const b0 = dv.getUint8(p), b1 = dv.getUint8(p + 1), b2 = dv.getUint8(p + 2), b3 = dv.getUint8(p + 3);
    return {
        sampleRate: (b0 << 12) | (b1 << 4) | (b2 >> 4),
        numChannels: ((b2 >> 1) & 0x07) + 1,
        bitsPerSample: (((b2 & 0x01) << 4) | (b3 >> 4)) + 1,
    };
}

// The sample rate the file was recorded at, read from its own header.
function nativeSampleRate(buf) {
    const dv = new DataView(buf, 0, Math.min(buf.byteLength, 65536));
    const flac = parseFlacHeader(dv);
    if (flac) return flac.sampleRate;
    const wav = parseWavHeader(dv);
    return wav ? wav.fmt.sampleRate : null;
}

// A whole decoded recording is large (5 min at 24 kHz ≈ 30 MB, 60 min ≈ 350 MB),
// so at most two are held at once whatever the caller's concurrency.
const MAX_PARALLEL_DECODES = 2;
let _decoding = 0;
const _decodeQueue = [];
async function withDecodeSlot(task) {
    if (_decoding >= MAX_PARALLEL_DECODES) await new Promise(resolve => _decodeQueue.push(resolve));
    _decoding++;
    try {
        return await task();
    } finally {
        _decoding--;
        const next = _decodeQueue.shift();
        if (next) next();
    }
}

// Fallback for FLAC/MP3 (or non-PCM WAV): decode the whole file, then slice.
// Decoding happens in an OfflineAudioContext running at the file's OWN rate:
// a regular AudioContext resamples to the sound card rate (usually 48 kHz),
// which would make a clip cut from FLAC differ from the same clip cut from
// the WAV. At the native rate a lossless FLAC yields exactly the WAV samples.
let _audioCtx = null;
async function decodeNative(buf, name) {
    const rate = nativeSampleRate(buf);
    if (rate && typeof OfflineAudioContext === 'function') {
        try {
            return await new OfflineAudioContext(1, 1, rate).decodeAudioData(buf);
        } catch (error) {
            // Rate outside what the browser allows: no lossless option left.
            if (error.name !== 'NotSupportedError') throw error;
        }
    }
    const magic = String.fromCharCode(...new Uint8Array(buf, 0, Math.min(4, buf.byteLength)));
    if (magic === 'fLaC' || /\.flac$/i.test(name || '')) {
        // Never cut a FLAC through the resampling path: the clip would not
        // match what the same recording gives as WAV.
        throw new Error('Unreadable FLAC header');
    }
    if (!_audioCtx) _audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    return _audioCtx.decodeAudioData(buf);    // mp3 / odd wav
}

async function cutByDecode(file, startSec, durSec) {
    return withDecodeSlot(() => cutDecoded(file, startSec, durSec));
}

async function cutDecoded(file, startSec, durSec) {
    const buf = await file.arrayBuffer();
    const audio = await decodeNative(buf, file.name);
    const sr = audio.sampleRate;
    let startFrame = Math.max(0, Math.floor(startSec * sr));
    if (startFrame >= audio.length) return null;
    let numFrames = Math.floor(durSec * sr);
    if (startFrame + numFrames > audio.length) numFrames = audio.length - startFrame;
    const channels = [];
    for (let c = 0; c < audio.numberOfChannels; c++) {
        channels.push(audio.getChannelData(c).subarray(startFrame, startFrame + numFrames));
    }
    return encodeWav(channels, sr);
}

    function windowStart(seg, shift) {
        const start = seg.start_s || 0;
        return start - Math.max(0, start + (shift || 0));
    }

    // Cut one planned segment out of its recording. `duration` and `shift` are
    // the operator's choices; a negative start is clamped, since a detection at
    // second 0 with a negative shift is still a valid clip.
    async function cut(file, seg, duration, shift) {
        let start = (seg.start_s || 0) + (shift || 0);
        if (start < 0) start = 0;
        const dur = duration || 5;
        if (/\.wav$/i.test(file.name)) {
            const w = await cutWavByBytes(file, start, dur);
            if (w) return w;                 // fast path succeeded
        }
        return await cutByDecode(file, start, dur);   // flac / mp3 / non-PCM wav
    }

    // Cut + upload one segment. The caller owns the counters and log wording.
    //   'saved' | 'duplicate' | 'nofile' | 'error'
    async function uploadOne(seg, opts) {
        const file = opts.fileForSegment
            ? opts.fileForSegment(seg)
            : opts.fileMap.get(recordingKey(seg.recording_filename));
        if (!file) return { status: 'nofile' };
        try {
            const blob = await cut(file, seg, opts.duration, opts.shift);
            if (!blob) return { status: 'nofile' };
            const fd = new FormData();
            fd.append('segment', blob,
                      seg.segment_filename.replace(/\.(flac|mp3)$/i, '.wav'));
            fd.append('species_name', seg.species_name || opts.speciesName || '');
            fd.append('species_id', seg.species_id);
            fd.append('detection_id', seg.detection_id);
            fd.append('recording_id', seg.recording_id);
            fd.append('segment_filename', seg.segment_filename);
            fd.append('confidence', seg.confidence);
            fd.append('location_name', seg.location_name || '');
            const modelId = (seg.model_id != null) ? seg.model_id : opts.modelId;
            if (modelId != null && modelId !== '') fd.append('model_id', modelId);
            // Where the detection sits in the clip, so the verifier hears exactly that window.
            fd.append('window_start_s', windowStart(seg, opts.shift));
            if (opts.selectionMethod) fd.append('selection_method', opts.selectionMethod);
            if (seg.recorded_date) fd.append('recorded_date', seg.recorded_date);
            if (seg.recorded_time) fd.append('recorded_time', seg.recorded_time);
            const r = await fetch(opts.uploadUrl, {
                method: 'POST',
                headers: { 'X-CSRFToken': opts.csrf },
                body: fd
            });
            const data = await r.json();
            if (data.success && data.status === 'saved') {
                return { status: 'saved', segmentId: data.segment_id };
            }
            if (data.success && data.status === 'duplicate') return { status: 'duplicate' };
            return { status: 'error', error: data.error || r.status };
        } catch (e) {
            return { status: 'error', error: e.message };
        }
    }

    // Run a whole plan through a small concurrency pool, mirroring the
    // fast-upload path in camera traps. `onResult(seg, outcome, done, total)`
    // fires after every item; the caller counts and renders.
    async function run(opts) {
        const plan = opts.plan || [];
        const total = plan.length;
        const queue = plan.slice();
        const concurrency = opts.concurrency || 4;
        let done = 0;
        const workers = [];
        for (let i = 0; i < concurrency; i++) {
            workers.push((async () => {
                while (queue.length) {
                    const seg = queue.shift();
                    const outcome = await uploadOne(seg, opts);
                    done++;
                    if (opts.onResult) opts.onResult(seg, outcome, done, total);
                }
            })());
        }
        await Promise.all(workers);
        return done;
    }

    // Index a picked folder by recordingKey (lowercase name without the audio
    // extension), which is how a plan's `recording_filename` is matched. If
    // both X.wav and X.flac are there, the WAV wins: it is cut without decoding.
    function indexFolder(files) {
        const map = new Map();
        for (const f of files) {
            if (!AUDIO_EXT.test(f.name)) continue;
            const key = recordingKey(f.name);
            if (!map.has(key) || /\.wav$/i.test(f.name)) map.set(key, f);
        }
        return map;
    }

    global.PamSegmentCutter = {
        AUDIO_EXT: AUDIO_EXT,
        recordingKey: recordingKey,
        encodeWav: encodeWav,
        parseWavHeader: parseWavHeader,
        parseFlacHeader: parseFlacHeader,
        cutWavByBytes: cutWavByBytes,
        cutByDecode: cutByDecode,
        nativeSampleRate: nativeSampleRate,
        cut: cut,
        uploadOne: uploadOne,
        run: run,
        indexFolder: indexFolder
    };
})(window);
