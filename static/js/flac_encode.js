// SPDX-License-Identifier: AGPL-3.0-only
// Browser-side FLAC encoding for the PAM audio upload page.
//
// PamFlac.toFlac(file) -> Promise<Blob>: a .flac file is returned as is; a PCM
// .wav (16 or 24 bit, any rate, mono or stereo) is encoded losslessly with
// libflac (static/vendor/libflac, MIT). Samples are never resampled or scaled:
// decoding the result gives exactly the WAV samples.
//
// PamFlac.createPool(n) -> {toFlac, close}: the same in n background workers (this
// file is also the worker script). Browsers slow down the timers of a hidden tab, so
// encoding on the page itself dropped from ~58 to ~10 files a minute; workers keep going.
(function (root) {
    'use strict';

    // The vendored encoder sits next to js/ in the same static folder.
    const IN_WORKER = typeof document === 'undefined';
    const SELF = IN_WORKER ? root.location.href : (document.currentScript && document.currentScript.src || '');
    const LIBFLAC_URL = SELF.replace(/js\/flac_encode\.js.*$/, 'vendor/libflac/libflac.min.wasm.js');
    const COMPRESSION = 5;            // libflac default level
    const FRAMES_PER_CALL = 65536;
    let loading = null;

    function loadLibFlac() {
        if (loading) return loading;
        loading = new Promise(function (resolve, reject) {
            if (root.Flac && root.Flac.isReady && root.Flac.isReady()) return resolve(root.Flac);
            function started() {
                const Flac = root.Flac;
                if (!Flac) return reject(new Error('FLAC encoder did not start'));
                if (Flac.isReady()) return resolve(Flac);
                Flac.on('ready', function () { resolve(Flac); });
            }
            if (IN_WORKER) {
                root.FLAC_SCRIPT_LOCATION = LIBFLAC_URL.replace(/[^/]*$/, '');   // where the .wasm is
                root.importScripts(LIBFLAC_URL);
                return started();
            }
            const s = document.createElement('script');
            s.src = LIBFLAC_URL;
            s.onerror = function () { reject(new Error('Cannot load the FLAC encoder')); };
            s.onload = started;
            document.head.appendChild(s);
        });
        return loading;
    }

    // RIFF/WAVE: format chunk + data chunk. Returns null if it is not plain PCM.
    function parseWav(dv) {
        if (dv.byteLength < 44 || dv.getUint32(0, false) !== 0x52494646 ||
            dv.getUint32(8, false) !== 0x57415645) return null;
        let off = 12, fmt = null, data = null;
        while (off + 8 <= dv.byteLength) {
            const id = dv.getUint32(off, false);
            let size = dv.getUint32(off + 4, true);
            const body = off + 8;
            if (id === 0x666d7420) {                       // 'fmt '
                let tag = dv.getUint16(body, true);
                if (tag === 0xFFFE && size >= 26) tag = dv.getUint16(body + 24, true);   // extensible
                fmt = {tag: tag, channels: dv.getUint16(body + 2, true),
                       rate: dv.getUint32(body + 4, true), bits: dv.getUint16(body + 14, true)};
            } else if (id === 0x64617461) {                // 'data'
                if (body + size > dv.byteLength) size = dv.byteLength - body;   // cut-off file
                data = {offset: body, length: size};
                break;
            }
            off = body + size + (size & 1);
        }
        if (!fmt || !data || fmt.tag !== 1) return null;
        if (fmt.bits !== 16 && fmt.bits !== 24) return null;
        if (fmt.channels < 1 || fmt.channels > 2) return null;
        return {rate: fmt.rate, channels: fmt.channels, bits: fmt.bits,
                offset: data.offset, length: data.length};
    }

    function hexToBytes(hex) {
        const out = new Uint8Array(16);
        for (let i = 0; i < 16; i++) out[i] = parseInt(hex.substr(i * 2, 2), 16);
        return out;
    }

    // The encoder streams its first STREAMINFO before it knows the frame sizes
    // and the MD5; the final one arrives in the metadata callback. Patch it in.
    function patchStreamInfo(bytes, m) {
        if (!m || bytes.length < 42) return;
        const d = 8;                                   // 'fLaC' + block header
        bytes[d + 4] = (m.min_framesize >> 16) & 255; bytes[d + 5] = (m.min_framesize >> 8) & 255; bytes[d + 6] = m.min_framesize & 255;
        bytes[d + 7] = (m.max_framesize >> 16) & 255; bytes[d + 8] = (m.max_framesize >> 8) & 255; bytes[d + 9] = m.max_framesize & 255;
        if (m.md5sum && m.md5sum.length === 32) bytes.set(hexToBytes(m.md5sum), d + 18);
    }

    async function encodeWav(file, onProgress) {
        const buf = await file.arrayBuffer();
        const dv = new DataView(buf);
        const wav = parseWav(dv);
        if (!wav) throw new Error('Not a 16/24-bit PCM WAV: ' + file.name);
        const Flac = await loadLibFlac();
        const bytesPer = wav.bits / 8;
        const frameBytes = bytesPer * wav.channels;
        const totalFrames = Math.floor(wav.length / frameBytes);
        if (totalFrames <= 0) throw new Error('Empty WAV: ' + file.name);

        const enc = Flac.create_libflac_encoder(wav.rate, wav.channels, wav.bits, COMPRESSION, totalFrames, false, 0);
        if (!enc) throw new Error('Cannot start the FLAC encoder');
        const chunks = [];
        let finalMeta = null, total = 0;
        const status = Flac.init_encoder_stream(enc,
            function (data) { chunks.push(new Uint8Array(data)); total += data.length; },
            function (meta) { finalMeta = meta; }, false);
        if (status !== 0) { Flac.FLAC__stream_encoder_delete(enc); throw new Error('FLAC init failed (' + status + ')'); }

        try {
            for (let frame = 0; frame < totalFrames; frame += FRAMES_PER_CALL) {
                const n = Math.min(FRAMES_PER_CALL, totalFrames - frame);
                const pcm = new Int32Array(n * wav.channels);
                let p = wav.offset + frame * frameBytes;
                if (wav.bits === 16) {
                    for (let i = 0; i < pcm.length; i++, p += 2) pcm[i] = dv.getInt16(p, true);
                } else {
                    for (let i = 0; i < pcm.length; i++, p += 3) {
                        pcm[i] = (dv.getUint8(p) | (dv.getUint8(p + 1) << 8) | (dv.getInt8(p + 2) << 16));
                    }
                }
                if (!Flac.FLAC__stream_encoder_process_interleaved(enc, pcm, n)) throw new Error('FLAC encoding failed');
                if (onProgress && (frame / FRAMES_PER_CALL) % 8 === 0) {
                    onProgress(frame / totalFrames);
                    await new Promise(function (r) { setTimeout(r, 0); });   // keep the page alive
                }
            }
            Flac.FLAC__stream_encoder_finish(enc);
        } finally {
            Flac.FLAC__stream_encoder_delete(enc);
        }
        const out = new Uint8Array(total);
        let at = 0;
        chunks.forEach(function (c) { out.set(c, at); at += c.length; });
        patchStreamInfo(out, finalMeta);
        if (onProgress) onProgress(1);
        return new Blob([out], {type: 'audio/flac'});
    }

    async function toFlac(file, onProgress) {
        if (/\.flac$/i.test(file.name)) return file;
        if (/\.wav$/i.test(file.name)) return encodeWav(file, onProgress);
        throw new Error('Only WAV and FLAC files are accepted: ' + file.name);
    }

    function createPool(size) {
        const idle = [], waiting = [], workers = [];
        let broken = typeof Worker === 'undefined' || !SELF;
        function drop(worker) {
            worker.terminate();
            workers.splice(workers.indexOf(worker), 1);
        }
        function next() {
            while (waiting.length && idle.length) run(idle.pop(), waiting.shift());
            // No worker left: encode on the page, slower but working.
            if (broken && !workers.length) waiting.splice(0).forEach(function (job) {
                toFlac(job.file).then(job.resolve, job.reject);
            });
        }
        function run(worker, job) {
            worker.onmessage = function (e) {
                idle.push(worker);
                if (e.data.blob) job.resolve(e.data.blob); else job.reject(new Error(e.data.error));
                next();
            };
            worker.onerror = function () {      // the worker itself failed, not this file
                broken = true;
                drop(worker);
                waiting.unshift(job);
                next();
            };
            worker.postMessage(job.file);
        }
        for (let i = 0; i < size && !broken; i++) {
            try {
                const w = new Worker(SELF);
                workers.push(w); idle.push(w);
            } catch (e) { broken = true; }
        }
        return {
            toFlac: function (file) {
                if (/\.flac$/i.test(file.name)) return Promise.resolve(file);
                return new Promise(function (resolve, reject) {
                    waiting.push({file: file, resolve: resolve, reject: reject});
                    next();
                });
            },
            close: function () { workers.slice().forEach(drop); },
        };
    }

    if (IN_WORKER) {
        root.onmessage = function (e) {
            toFlac(e.data).then(function (blob) { root.postMessage({blob: blob}); },
                                function (err) { root.postMessage({error: err.message}); });
        };
    }

    root.PamFlac = {toFlac: toFlac, createPool: createPool, parseWav: parseWav, loadLibFlac: loadLibFlac};
})(typeof window !== 'undefined' ? window : this);
