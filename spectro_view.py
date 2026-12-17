# SPDX-License-Identifier: AGPL-3.0-only
"""Custom spectrogram views for the PAM verification page (2026-12-17).

The default spectrogram (0 Hz to Nyquist, magma, no cleaning) is rendered once by
``utils.generate_spectrogram_image`` and kept next to the segment. Any other view
(frequency bands, colour map, noise cleaning, contrast) is rendered here on the
fly, in memory, and never written to disk: band combinations are too many to keep.

Band strips follow ``pam-utils/listening_sheet/spectro.py`` (Eurasian Pygmy Owl
paper): 1-3 horizontal strips sharing one time axis, highest band on top, so a
faint call in a narrow band is enlarged instead of being lost. "Cleaning"
whitens every frequency row (its median over time is removed), which flattens
steady noise such as wind or a stream. Audio is never changed here.

The plot keeps the default image's horizontal geometry (axes from 12 % to 98.4 %
of the width): the page's playback line and click-to-seek rely on it.
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import numpy as np

# Horizontal geometry shared with utils.generate_spectrogram_image and the page
# (SPECTROGRAM_PADDING_LEFT_PERCENT = 12.0, _RIGHT_PERCENT = 1.6).
AXES_LEFT = 0.12
AXES_RIGHT = 0.984

MAX_BANDS = 3
MIN_BAND_WIDTH_HZ = 100
DEFAULT_TOP_HZ = 12000      # what the slider shows by default (24 kHz recorders)

# Name on the wire -> matplotlib colour map. Order = order in the page's list.
COLORMAPS = {
    'magma': 'magma',          # current default
    'gray': 'gray_r',          # black on white, as in the owl paper
    'gray_inv': 'gray',        # white on black
    'viridis': 'viridis',
}
DEFAULT_COLORMAP = 'magma'

CONTRAST_MIN, CONTRAST_MAX = -5, 5
DEFAULT_FLOOR_DB = -70       # vmin of the default image (relative to the loudest bin)

N_FFT = 4096
HOP = 256

Band = Tuple[float, float]


@dataclass(frozen=True)
class ViewSpec:
    """One custom view. ``bands`` None = the whole range (0 Hz to Nyquist)."""
    bands: Optional[Tuple[Band, ...]] = None
    colormap: str = DEFAULT_COLORMAP
    denoise: bool = False
    contrast: int = 0
    dark: bool = False

    def is_default(self) -> bool:
        """True when the cached default image shows exactly this view."""
        return (self.bands is None and self.colormap == DEFAULT_COLORMAP
                and not self.denoise and self.contrast == 0 and not self.dark)


def parse_bands(spec) -> Optional[Tuple[Band, ...]]:
    """``"0-12000,1100-1800"`` (Hz) or a list of ``[low, high]`` -> sorted band tuples.

    Empty / None -> None (whole range). Raises ValueError on anything malformed:
    more than MAX_BANDS, negative, low >= high, narrower than MIN_BAND_WIDTH_HZ.
    Bands are returned by upper limit, highest first (top strip first), so an
    overview band sits above the zooms inside it. Upper limits above
    Nyquist are clamped at render time, not here (the file is not known yet).
    """
    if spec is None or spec == '' or spec == []:
        return None
    if isinstance(spec, str):
        pairs = [p.strip().split('-') for p in spec.split(',') if p.strip()]
    else:
        pairs = list(spec)
    if not 1 <= len(pairs) <= MAX_BANDS:
        raise ValueError(f'give 1 to {MAX_BANDS} bands')
    out = []
    for pair in pairs:
        if len(pair) != 2:
            raise ValueError('a band is "low-high" in Hz')
        try:
            lo, hi = float(pair[0]), float(pair[1])
        except (TypeError, ValueError):
            raise ValueError('band limits must be numbers (Hz)')
        if not (np.isfinite(lo) and np.isfinite(hi)) or lo < 0 or hi - lo < MIN_BAND_WIDTH_HZ:
            raise ValueError(f'each band needs 0 <= low and high - low >= {MIN_BAND_WIDTH_HZ} Hz')
        if hi > 500000:
            raise ValueError('upper limit too high')
        out.append((round(lo), round(hi)))
    # Highest upper limit on top; on a tie the wider band (the overview) first.
    out.sort(key=lambda b: (b[1], b[1] - b[0]), reverse=True)
    return tuple(out)


def parse_view(args) -> ViewSpec:
    """Build a ViewSpec from request args (a dict-like). Raises ValueError on bad input."""
    cmap = (args.get('cmap') or DEFAULT_COLORMAP).strip()
    if cmap not in COLORMAPS:
        raise ValueError('unknown colour map')
    try:
        contrast = int(args.get('contrast') or 0)
    except (TypeError, ValueError):
        raise ValueError('contrast must be an integer')
    if not CONTRAST_MIN <= contrast <= CONTRAST_MAX:
        raise ValueError(f'contrast must be within {CONTRAST_MIN}..{CONTRAST_MAX}')
    flag = lambda key: str(args.get(key) or '').lower() in ('1', 'true', 'on', 'yes')
    return ViewSpec(bands=parse_bands(args.get('bands')), colormap=cmap,
                    denoise=flag('denoise'), contrast=contrast, dark=flag('dark'))


def clamp_bands(bands: Optional[Tuple[Band, ...]], nyquist: float) -> List[Band]:
    """Bands limited to [0, nyquist]; a band that falls entirely above Nyquist is dropped.

    None -> one band over the whole range. Never returns an empty list.
    """
    if not bands:
        return [(0.0, float(nyquist))]
    out = [(float(lo), float(min(hi, nyquist))) for lo, hi in bands if lo < nyquist - MIN_BAND_WIDTH_HZ / 2]
    return out or [(0.0, float(nyquist))]


def display_range(power_db: np.ndarray, rows: np.ndarray, view: ViewSpec):
    """(image, vmin, vmax) for a power spectrogram in dB (freq x time).

    Plain view: relative to the loudest bin, floor -70 dB as the default image,
    contrast moves the floor by 6 dB a step (left = fainter sounds visible).
    Cleaned view: every frequency row minus its median over time; the colour
    scale starts a few dB above the row's typical level and ends at the 99.7th
    percentile of the shown rows (at least 12 dB), as in the owl paper.
    """
    if view.denoise:
        img = power_db - np.median(power_db, axis=1, keepdims=True)
        shown = img[rows] if rows.any() else img
        top = float(np.percentile(shown, 99.7)) if shown.size else 12.0
        vmin = 4.0 + 1.5 * view.contrast
        return img, vmin, max(top, vmin + 8.0, 12.0)
    img = power_db - float(power_db.max()) if power_db.size else power_db
    vmin = DEFAULT_FLOOR_DB + 6.0 * view.contrast
    return img, vmin, 0.0


def _load_mono(path: str):
    """(samples float32, sample rate) of a WAV/FLAC file, first channel."""
    try:
        import soundfile as sf
        x, rate = sf.read(path, dtype='float32', always_2d=True)
        return x[:, 0], int(rate)
    except Exception:
        import librosa
        y, rate = librosa.load(path, sr=None, mono=True)
        return y.astype('float32'), int(rate)


# Strip heights of a multi-band view (2026-12-17, owner's request): every strip shares
# one vertical scale, so a narrow zoom is a short strip and the wide band stays tall.
# The scale is at most HZ_PER_CM (narrow sets are not stretched beyond it); when the
# bands together would be taller than MAX_PLOT_IN the scale shrinks to fit. A strip
# never gets thinner than MIN_STRIP_IN, so its ticks stay readable (it then breaks
# the common scale slightly). One band keeps the default image's size.
HZ_PER_CM = 500
MAX_PLOT_IN = 5.0
MIN_STRIP_IN = 0.6
STRIP_GAP_IN = 0.2
SINGLE_STRIP_IN = 2.25          # 3 in figure minus the default margins


def strip_heights(bands) -> list:
    """Height in inches of each band's strip, in the order the bands are drawn."""
    if len(bands) <= 1:
        return [SINGLE_STRIP_IN]
    widths = [float(hi - lo) for lo, hi in bands]
    in_per_hz = min(1.0 / (HZ_PER_CM * 2.54), MAX_PLOT_IN / sum(widths))
    return [max(MIN_STRIP_IN, w * in_per_hz) for w in widths]


# Vertical margins of a custom view, inches (the same absolute margins as the default image).
BOTTOM_MARGIN_IN, TOP_MARGIN_IN = 0.6, 0.15
# Default cached image (utils.generate_spectrogram_image): axes [0.12, 0.20, 0.864, 0.75],
# linear 0 Hz .. Nyquist.
DEFAULT_AXES_BOTTOM, DEFAULT_AXES_TOP = 0.20, 0.95


def vertical_layout(bands, nyquist: float) -> list:
    """Where each strip sits in a custom view: ``[(lo, hi, top, bottom), ...]``.

    ``top`` / ``bottom`` are fractions of the image height from its top edge, strips in
    drawing order (highest band first). The page's pointer read-out mirrors this
    (static/js/spectro_view.js ``layoutFor``); the test checks both against the PNG.
    """
    bands = clamp_bands(bands, nyquist)
    strips = strip_heights(bands)
    gap = STRIP_GAP_IN if len(bands) > 1 else 0.0
    height = BOTTOM_MARGIN_IN + TOP_MARGIN_IN + sum(strips) + gap * (len(bands) - 1)
    out, y = [], TOP_MARGIN_IN
    for (lo, hi), h in zip(bands, strips):
        out.append((lo, hi, y / height, (y + h) / height))
        y += h + gap
    return out


def _khz(v, _pos=None):
    return f'{v / 1000:.1f}' if v % 1000 else f'{v / 1000:.0f}'


def render_view(path: str, view: ViewSpec) -> bytes:
    """Render ``path`` with ``view`` and return PNG bytes. Nothing is written to disk."""
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.ticker import FuncFormatter, MaxNLocator
    from scipy.signal import stft

    y, rate = _load_mono(path)
    duration = len(y) / rate if rate else 0.0
    nyquist = rate / 2.0
    bands = clamp_bands(view.bands, nyquist)

    nper = min(N_FFT, max(256, len(y)))
    # Centred frames (zero padding at both ends), like librosa's default image, so
    # frame k sits at k * hop seconds and the strip spans 0..duration.
    freqs, _times, Z = stft(y, fs=rate, nperseg=nper, noverlap=nper - min(HOP, nper // 2))
    power_db = 10.0 * np.log10(np.abs(Z) ** 2 + 1e-12)
    rows = np.zeros(len(freqs), dtype=bool)
    for lo, hi in bands:
        rows |= (freqs >= lo) & (freqs <= hi)
    img, vmin, vmax = display_range(power_db, rows, view)

    face = '#1e1e1e' if view.dark else 'white'
    ink = '#d6d6d6' if view.dark else 'black'
    n = len(bands)
    bottom_in, top_in = BOTTOM_MARGIN_IN, TOP_MARGIN_IN
    strips = strip_heights(bands)
    gap_in = STRIP_GAP_IN if n > 1 else 0.0
    height = bottom_in + top_in + sum(strips) + gap_in * (n - 1)
    fig = Figure(figsize=(max(6, duration * 1.2), height), dpi=100, facecolor=face)
    FigureCanvasAgg(fig)
    gs = fig.add_gridspec(n, 1, left=AXES_LEFT, right=AXES_RIGHT,
                          bottom=bottom_in / height, top=1 - top_in / height,
                          height_ratios=strips, hspace=gap_in / (sum(strips) / n))
    cmap = COLORMAPS[view.colormap]
    for i, (lo, hi) in enumerate(bands):
        ax = fig.add_subplot(gs[i, 0])
        k = (freqs >= lo) & (freqs <= hi)
        if k.sum() >= 2:
            ax.imshow(img[k], origin='lower', aspect='auto', cmap=cmap, vmin=vmin, vmax=vmax,
                      extent=(0, duration, float(freqs[k][0]), float(freqs[k][-1])),
                      interpolation='nearest')
        ax.set_xlim(0, duration)
        ax.set_ylim(lo, hi)
        ax.set_facecolor(face)
        ax.yaxis.set_major_locator(MaxNLocator(nbins=4 if n == 1 else (3 if strips[i] >= 0.9 else 2), steps=[1, 2, 2.5, 5, 10]))
        ax.yaxis.set_major_formatter(FuncFormatter(_khz))
        ax.tick_params(colors=ink, labelsize=8 if n > 1 else 10)
        for spine in ax.spines.values():
            spine.set_color(ink)
        ax.set_ylabel('kHz', color=ink, fontsize=8 if n > 1 else 10)
        if i < n - 1:
            ax.tick_params(labelbottom=False)
        else:
            ax.set_xlabel('sec', color=ink)
    buf = io.BytesIO()
    fig.savefig(buf, format='png', facecolor=face)
    return buf.getvalue()


def sample_rate_of(path: str) -> Optional[int]:
    """Sample rate from the file header, or None (cheap: reads no audio)."""
    try:
        import soundfile as sf
        return int(sf.info(path).samplerate)
    except Exception:
        return None


# --- Presets ---------------------------------------------------------------

def preset_bands_json(bands: Tuple[Band, ...]) -> list:
    """Bands as stored in pam_spectrogram_presets.bands (list of [low, high] Hz)."""
    return [[int(lo), int(hi)] for lo, hi in bands]
