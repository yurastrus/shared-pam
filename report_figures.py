# SPDX-License-Identifier: AGPL-3.0-only
"""Every map and chart of the downloadable reports, in one visual style.

THIS FILE IS THE SAME, BYTE FOR BYTE, IN shared-ct AND shared-pam. The modules
never import each other (camera traps also run in myproject, without PAM), so
the style is shared as an identical copy and ``tests/test_report_figures.py`` in
biomon fails when the copies differ. Change one, copy it over the other.
Nothing here knows about cameras or recorders: callers pass numbers and texts.

Rules of the style (reasons in ``REPORT_FORMAT.md``, section "Figures"):

* a figure is drawn at its printed size and inserted at exactly that size, so
  the point sizes below are what the reader gets on A4;
* black and grey, because these reports are mostly printed in black and white. The
  one colour is ``MARKER``, the red of the circles on maps: grey circles were lost
  among the grey ponds and the black boundary (owner, 2026-12-31). It prints as a
  dark grey. Every circle is opaque and has a white halo. In charts one tone per meaning: ``SPECIES`` (dark) for anything about a species,
  ``EFFORT`` (middle grey) for the work of the devices, ``PAST`` (light grey) for
  earlier years; the rest is said by hollow marks, hatching and direct labels;
* no chart has several species in one frame: each species has its own panel;
* maps follow the Chronicle of Nature of the Roztochya reserve (``litopys-generator``):
  roads, rivers, ponds and villages as light grey lines on white, the boundary the
  heaviest line. They come from OpenStreetMap as vectors; pale map tiles are the
  fallback when the vector service does not answer;
* legend, scale bar and north arrow stand under the map, never over the data;
* a month without devices in the field is hatched, which is not the same as zero.
"""
import hashlib
import io
import json
import logging
import math
import os
import textwrap
import time

from . import report_kit as rk

log = logging.getLogger(__name__)

# ─── Style ────────────────────────────────────────────────────────────────────

SPECIES = '#383838'
PAST = '#9C9C9C'
EFFORT = '#7A7A7A'
INK = '#222222'
MUTED = '#5C5C5C'
GRID = '#E3E3E3'
MARKER = '#D62839'         # circles on maps, the only colour of the reports
HALO_PT = 1.3              # white ring around every circle on a map
NO_DATA_FILL = '#F1F1F1'
NO_DATA_HATCH = '#C4C4C4'

WATER_FILL = '#D9D9D9'
WATER_LINE = '#A6A6A6'
ROAD = '#BDBDBD'
PLACE = '#4A4A4A'
TERRITORY_FILL = '#F5F5F5'

FONT_PT = 8
SMALL_PT = 7
TITLE_PT = 8.5
AXIS_LW = 0.6
DPI = 300

WIDTH_CM = 17.0            # the text width of the page
MAP_ASPECT = 1.3           # width / height of every map
SPECIES_MAP_WIDTH_CM = 13.0   # two maps fit on a page, even with captions of two lines
STRIP_CM = 1.35            # legend and scale bar under a map
PANEL_CM = 3.3             # height of one row of small panels: two figures of six fit on a page
COLUMNS = 2
MARKER_MIN, MARKER_MAX = 14, 200   # areas in pt²; the area is proportional to the value
FULL_SIZE_FROM = 10        # a species with two records does not get the largest circle

BASEMAP_TARGET_PX = 850    # few pixels = place names of the tiles stay readable in print
BASEMAP_WHITE = 0.6       # share of white mixed into the grey basemap

FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fonts')
_fonts = {}


def _font(size=FONT_PT, bold=False):
    """Liberation Sans from the package: the server and a laptop draw the same figure."""
    from matplotlib.font_manager import FontProperties
    name = 'LiberationSans-Bold.ttf' if bold else 'LiberationSans-Regular.ttf'
    path = _fonts.get(name)
    if path is None:
        path = os.path.join(FONT_DIR, name)
        path = _fonts[name] = path if os.path.exists(path) else ''
    if path:
        return FontProperties(fname=path, size=size)
    return FontProperties(family='DejaVu Sans', size=size, weight='bold' if bold else 'normal')


class Picture(io.BytesIO):
    """PNG bytes with the width the figure was drawn for (``DocxWriter.figure`` reads it)."""

    width_cm = WIDTH_CM


def _figure(width_cm, height_cm, layout=None):
    """A Figure with an Agg canvas, without pyplot (reports are built in threads)."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    fig = Figure(figsize=(width_cm / 2.54, height_cm / 2.54), layout=layout, facecolor='white')
    FigureCanvasAgg(fig)
    return fig


def _map_image(img):
    """A palette image of greys plus the marker red blended to white and to black: small files.

    Pillow's own ``quantize`` rounds colours and turns the white of the page into a light grey.
    """
    import numpy as np
    from PIL import Image
    red = [int(MARKER[i:i + 2], 16) for i in (1, 3, 5)]
    colours = [[round(k * 255 / 127)] * 3 for k in range(128)]
    for end in (255, 0):
        colours += [[round(c + (end - c) * k / 64) for c in red] for k in range(64)]
    palette = np.array(colours)
    rgb = np.asarray(img.convert('RGB')).astype(np.int32)
    index = np.rint(rgb[..., 0] * 127 / 255).astype(np.uint8)       # right for every grey pixel
    tinted = (rgb[..., 0] != rgb[..., 1]) | (rgb[..., 1] != rgb[..., 2])
    if tinted.any():
        found, back = np.unique(rgb[tinted], axis=0, return_inverse=True)
        nearest = ((found[:, None, :] - palette[None]) ** 2).sum(axis=2).argmin(axis=1)
        index[tinted] = nearest[back.ravel()]
    out = Image.fromarray(index, mode='P')
    out.putpalette(palette.astype(np.uint8).tobytes())
    return out


def _png(fig, colour=False):
    """The whole canvas (no tight box: it would change the printed size), grey unless it is a map."""
    from PIL import Image
    raw = io.BytesIO()
    fig.savefig(raw, format='png', dpi=DPI)
    raw.seek(0)
    img = Image.open(raw)
    img = _map_image(img) if colour else img.convert('L')
    out = Picture()
    img.save(out, format='PNG', optimize=True, dpi=(DPI, DPI))
    out.seek(0)
    out.width_cm = fig.get_figwidth() * 2.54
    return out


def number(value, lang):
    """Number as in the tables: no trailing zeros, decimal comma in Ukrainian."""
    out = f'{value:.10g}'
    return out if lang == 'en' else out.replace('.', ',')


def _axes_style(ax, lang, grid='y', integer=False):
    from matplotlib.ticker import FuncFormatter, MaxNLocator
    for side in ('top', 'right'):
        ax.spines[side].set_visible(False)
    for side in ('left', 'bottom'):
        ax.spines[side].set_linewidth(AXIS_LW)
        ax.spines[side].set_color(INK)
    ax.tick_params(width=AXIS_LW, length=2.5, color=INK, labelcolor=INK, pad=2)
    ax.set_axisbelow(True)
    if grid:
        ax.grid(axis=grid, color=GRID, linewidth=0.5)
        axis = ax.yaxis if grid == 'y' else ax.xaxis
        axis.set_major_locator(MaxNLocator(nbins=4, integer=integer, steps=[1, 2, 2.5, 5, 10]))
        axis.set_major_formatter(FuncFormatter(lambda v, _pos: number(round(v, 6), lang)))
    _tick_fonts(ax)


def _tick_fonts(ax):
    for label in ax.get_xticklabels() + ax.get_yticklabels():
        label.set_fontproperties(_font(SMALL_PT))


def _top(ax, values, floor=0.0):
    """Y axis from zero with room above the highest value; an all-zero panel still has a scale."""
    best = max([v for v in values if v is not None and v == v] + [floor])
    ax.set_ylim(0, best * 1.08 if best > 0 else 1)


def _panel_title(ax, text):
    ax.set_title('\n'.join(textwrap.wrap(text, 46)[:2]), loc='left', pad=4, color=INK,
                 fontproperties=_font(TITLE_PT, bold=True))


def _axis_name(fig, text, side='y'):
    """One name for a whole figure instead of a copy at every panel."""
    if side == 'y':
        fig.supylabel(text, fontproperties=_font(FONT_PT), color=INK)
    else:
        fig.supxlabel(text, fontproperties=_font(FONT_PT), color=INK)


def _no_data(ax, positions):
    """Hatched background where no device worked."""
    for x in positions:
        ax.axvspan(x - 0.5, x + 0.5, facecolor=NO_DATA_FILL, edgecolor=NO_DATA_HATCH, hatch='////',
                   linewidth=0, zorder=0)


def _legend_below(fig, handles):
    legend = fig.legend(handles=handles, loc='outside lower center', ncol=len(handles), frameon=False,
                        prop=_font(SMALL_PT), handlelength=1.6, columnspacing=1.8, borderaxespad=0.2)
    for text in legend.get_texts():
        text.set_color(INK)


# ─── Maps ─────────────────────────────────────────────────────────────────────

def marker_areas(values, vmax=None):
    """Marker areas in pt², proportional to the values; tiny ones keep a visible minimum."""
    if not values:
        return []
    vmax = max(vmax or max(values), FULL_SIZE_FROM)
    return [max(MARKER_MIN, MARKER_MAX * v / vmax) for v in values]


def legend_values(vmax):
    """Up to three round values for the size legend, the largest one being the true maximum."""
    vmax = int(math.ceil(vmax or 1))
    out = {vmax}
    for part in (0.1, 0.4):
        raw = vmax * part
        if raw < 1:
            out.add(1)
            continue
        step = 10 ** math.floor(math.log10(raw))
        out.add(int(min((1, 2, 5, 10), key=lambda m: abs(m * step - raw)) * step))
    return sorted(out)


def _scale_length(width_m):
    """Round length close to a fifth of the map width."""
    target = width_m / 5
    steps = [m * 10 ** e for e in range(1, 6) for m in (1, 2, 5)]
    return max([s for s in steps if s <= target] or steps[:1])


# Vector context from OpenStreetMap. The wider the map, the fewer kinds of lines.
OVERPASS_URLS = ('https://overpass-api.de/api/interpreter',
                 'https://overpass.private.coffee/api/interpreter')
OVERPASS_TIMEOUT_S = 25
CONTEXT_CACHE_DAYS = 365          # reports of one year show the same map
ROAD_WIDTHS = {'motorway': 1.5, 'trunk': 1.5, 'primary': 1.4, 'secondary': 1.1, 'tertiary': 0.8,
               'unclassified': 0.5}
MAX_PLACES = 16


def _width_km(extent):
    cy = (extent[2] + extent[3]) / 2
    lat = 2 * math.atan(math.exp(cy * math.pi / rk.WEB_MERCATOR_HALF)) - math.pi / 2
    return (extent[1] - extent[0]) * math.cos(lat) / 1000


def _lonlat(x, y):
    return (x * 180.0 / rk.WEB_MERCATOR_HALF,
            math.degrees(2 * math.atan(math.exp(y * math.pi / rk.WEB_MERCATOR_HALF)) - math.pi / 2))


def _context_query(extent):
    (west, south), (east, north) = _lonlat(extent[0], extent[2]), _lonlat(extent[1], extent[3])
    # Rounded outwards: a point more or less at the edge does not ask for the area again.
    box = (math.floor(south * 50) / 50, math.floor(west * 50) / 50, math.ceil(north * 50) / 50,
           math.ceil(east * 50) / 50)
    km = _width_km(extent)
    roads = 'motorway|trunk|primary|secondary' + ('|tertiary' if km < 70 else '') + (
        '|unclassified' if km < 25 else '')
    waterways = 'river' + ('|canal|stream' if km < 25 else '')
    places = 'city|town' + ('|village' if km < 70 else '')
    return (f'[out:json][timeout:{OVERPASS_TIMEOUT_S}][bbox:{",".join(f"{v:.2f}" for v in box)}];('
            f'way["highway"~"^({roads})$"];way["waterway"~"^({waterways})$"];'
            f'way["natural"="water"];relation["natural"="water"];node["place"~"^({places})$"];);out geom qt;')


def _context_elements(extent, tiles):
    """OSM elements of the area from the disk cache or Overpass; None when neither works."""
    query = _context_query(extent)
    kept = getattr(tiles, 'context', None)
    if kept is not None and kept[0] == query:       # every map of one report has the same frame
        return kept[1]
    path = os.path.join(tiles.cache_dir, 'vector', hashlib.sha1(query.encode()).hexdigest() + '.json')
    elements, age = None, None
    try:
        with open(path, encoding='utf-8') as fh:
            elements = json.load(fh)
        age = time.time() - os.path.getmtime(path)
    except (OSError, ValueError):
        pass
    if tiles.enabled and (elements is None or age > CONTEXT_CACHE_DAYS * 86400):
        import requests
        for url in OVERPASS_URLS:
            try:
                resp = requests.post(url, data={'data': query}, timeout=OVERPASS_TIMEOUT_S + 5,
                                     headers={'User-Agent': tiles.user_agent})
                resp.raise_for_status()
                answer = resp.json()
                # An overloaded server answers 200 with a remark and a part of the data.
                if answer.get('remark') or not answer.get('elements'):
                    raise ValueError(answer.get('remark') or 'empty answer')
            except (requests.RequestException, ValueError) as exc:
                log.info('OSM vector data unavailable at %s: %s', url, exc)
                continue
            elements = answer['elements']
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = f'{path}.{os.getpid()}.tmp'
                with open(tmp, 'w', encoding='utf-8') as fh:
                    json.dump(elements, fh, ensure_ascii=False)
                os.replace(tmp, path)
            except OSError as exc:
                log.info('OSM vector data not cached: %s', exc)
            break
    tiles.context = (query, elements)
    return elements


def _line(geometry):
    return [rk.to_mercator(p['lon'], p['lat']) for p in geometry or () if p]


def _water_polygons(el):
    from shapely.geometry import LineString, Polygon
    from shapely.ops import polygonize, unary_union
    if el['type'] == 'way':
        ring = _line(el.get('geometry'))
        return [Polygon(ring).buffer(0)] if len(ring) > 3 and ring[0] == ring[-1] else []
    parts = {'outer': [], 'inner': []}
    for member in el.get('members') or ():
        line = _line(member.get('geometry'))
        if len(line) > 1:
            parts['inner' if member.get('role') == 'inner' else 'outer'].append(LineString(line))
    if not parts['outer']:
        return []
    shape = unary_union(list(polygonize(unary_union(parts['outer']))))
    if parts['inner']:
        shape = shape.difference(unary_union(list(polygonize(unary_union(parts['inner'])))))
    return [g for g in getattr(shape, 'geoms', [shape]) if g.geom_type == 'Polygon' and not g.is_empty]


def _polygon_path(poly):
    """One path with its holes, so that islands stay white."""
    import numpy as np
    from matplotlib.path import Path
    points, codes = [], []
    for ring in (poly.exterior, *poly.interiors):
        xy = np.asarray(ring.coords)[:, :2]
        points.append(xy)
        codes += [Path.MOVETO] + [Path.LINETO] * (len(xy) - 2) + [Path.CLOSEPOLY]
    return Path(np.concatenate(points), codes)


def _draw_context(ax, elements, extent):
    """Water, rivers and roads; returns the places [(rank, tags, x, y)] for the labels."""
    from matplotlib.collections import LineCollection, PathCollection
    ponds, rivers, streams, roads, places = [], [], [], {}, []
    smallest = ((extent[1] - extent[0]) / 400) ** 2       # specks below a quarter of a millimetre
    for el in elements:
        tags = el.get('tags') or {}
        if el['type'] == 'node':
            x, y = rk.to_mercator(el['lon'], el['lat'])
            rank = {'city': 0, 'town': 1}.get(tags.get('place'), 2)
            places.append((rank, tags, x, y))
        elif tags.get('natural') == 'water':
            for poly in _water_polygons(el):
                if poly.geom_type == 'Polygon' and poly.area > smallest:
                    ponds.append(_polygon_path(poly))
        elif 'waterway' in tags:
            (rivers if tags['waterway'] == 'river' else streams).append(_line(el.get('geometry')))
        elif tags.get('highway') in ROAD_WIDTHS:
            roads.setdefault(tags['highway'], []).append(_line(el.get('geometry')))
    if ponds:
        ax.add_collection(PathCollection(ponds, facecolor=WATER_FILL, edgecolor=WATER_LINE, linewidth=0.3,
                                         zorder=0.5), autolim=False)
    for lines, width in ((streams, 0.35), (rivers, 0.9)):
        ax.add_collection(LineCollection(lines, colors=WATER_LINE, linewidths=width, zorder=0.6), autolim=False)
    for kind, lines in roads.items():
        ax.add_collection(LineCollection(lines, colors=ROAD, linewidths=ROAD_WIDTHS[kind], capstyle='round',
                                         zorder=0.8), autolim=False)
    return places


def _draw_places(fig, ax, places, marks, boundary, lang):
    """Villages with names, each in a spot free of data points and of other names, or not at all."""
    from matplotlib.patheffects import withStroke
    renderer = fig.canvas.get_renderer()
    px = fig.dpi / 72
    frame = ax.get_window_extent(renderer)
    taken = []
    for lon, lat, area in marks:
        x, y = ax.transData.transform(rk.to_mercator(lon, lat))
        radius = (math.sqrt(area / math.pi) + 1) * px
        taken.append((x - radius, y - radius, x + radius, y + radius))

    edge = None
    if boundary is not None:
        from shapely.ops import transform
        edge = transform(lambda x, y, z=None: tuple(ax.transData.transform(list(zip(x, y))).T),
                         rk.geom_to_mercator(boundary).boundary)

    def crosses_boundary(box):
        from shapely.geometry import box as rectangle
        return edge is not None and edge.intersects(rectangle(*box))

    def unreadable(box):
        """The boundary runs through the name, not just over its edge."""
        from shapely.geometry import box as rectangle
        return edge is not None and edge.intersection(rectangle(*box)).length > 0.8 * (box[2] - box[0])

    def free(box):
        return (box[0] > frame.x0 + 2 * px and box[2] < frame.x1 - 2 * px and box[1] > frame.y0 + 2 * px
                and box[3] < frame.y1 - 2 * px
                and not any(box[0] < b[2] and box[2] > b[0] and box[1] < b[3] and box[3] > b[1] for b in taken))
    drawn = 0
    for _rank, tags, x, y in sorted(places, key=lambda p: (p[0], -int(p[1].get('population') or 0)
                                                          if str(p[1].get('population') or 0).isdigit() else 0,
                                                          p[1].get('name') or '')):
        name = (tags.get('name:en') if lang == 'en' else tags.get('name:uk')) or tags.get('name')
        if not name or drawn >= MAX_PLACES:
            continue
        cx, cy = ax.transData.transform((x, y))
        dot = (cx - 2.5 * px, cy - 2.5 * px, cx + 2.5 * px, cy + 2.5 * px)
        if not free(dot):
            continue
        spots = []
        for dx, dy, ha, va in ((4, -1, 'left', 'top'), (4, 1, 'left', 'bottom'), (-4, -1, 'right', 'top'),
                               (-4, 1, 'right', 'bottom')):
            item = ax.annotate(name, (x, y), xytext=(dx, dy), textcoords='offset points', ha=ha, va=va,
                               color=PLACE, fontproperties=_font(SMALL_PT), zorder=2.5,
                               path_effects=[withStroke(linewidth=2, foreground='white')])
            size = item.get_window_extent(renderer)
            box = (size.x0, size.y0, size.x1, size.y1)
            if free(box) and not unreadable(box):
                spots.append((crosses_boundary(box), len(spots), item, box))
            else:
                item.remove()
        if not spots:
            continue
        # A name off the boundary when there is such a spot, over it otherwise.
        spots.sort(key=lambda spot: spot[:2])
        for spot in spots[1:]:
            spot[2].remove()
        ax.scatter([x], [y], s=11, facecolors='white', edgecolors=PLACE, linewidths=0.8, zorder=2.4)
        taken += [dot, spots[0][3]]
        drawn += 1


def _basemap(ax, extent, tiles):
    import numpy as np
    img, img_extent = tiles.mosaic(extent, target_px=BASEMAP_TARGET_PX)
    if img is None:
        return False
    grey = np.asarray(img, dtype=float) @ (0.299, 0.587, 0.114) / 255.0
    ax.imshow(BASEMAP_WHITE + (1 - BASEMAP_WHITE) * grey, extent=img_extent, cmap='gray', vmin=0, vmax=1,
              interpolation='lanczos', zorder=0)
    return True


def _boundary(ax, boundary, fill):
    merc = rk.geom_to_mercator(boundary)
    for poly in getattr(merc, 'geoms', [merc]):
        if poly.geom_type != 'Polygon':
            continue
        for ring in (poly.exterior, *poly.interiors):
            xs, ys = ring.xy
            if ring is poly.exterior and fill:
                ax.fill(xs, ys, facecolor=TERRITORY_FILL, edgecolor='none', zorder=0.3)
            elif fill:
                ax.fill(xs, ys, facecolor='white', edgecolor='none', zorder=0.31)
            ax.plot(xs, ys, color='white', linewidth=3.0, solid_joinstyle='round', zorder=2)
            ax.plot(xs, ys, color='black', linewidth=1.4, solid_joinstyle='round', zorder=2.1)


def _merge_places(points, empty, extent, width_cm):
    """One mark for locations that would lie on top of each other in print.

    A camera that returns to the same tree next season is a new location in the
    data; two marks there would look like a target sign. The values are added up
    and the hollow mark goes when something was recorded at the place.
    """
    near = math.sqrt(MARKER_MIN / math.pi) / 72 * 2.54 / width_cm * (extent[1] - extent[0])

    def same(a, b):
        (ax, ay), (bx, by) = rk.to_mercator(a[0], a[1]), rk.to_mercator(b[0], b[1])
        return math.hypot(ax - bx, ay - by) < near
    merged = []
    for lon, lat, value in sorted(points, key=lambda p: -p[2]):
        home = next((m for m in merged if same(m, (lon, lat))), None)
        if home:
            home[2] += value
        else:
            merged.append([lon, lat, value])
    hollow = []
    for place in empty:
        if not any(same(place, other) for other in merged + hollow):
            hollow.append(place)
    return [tuple(m) for m in merged], hollow


def _circle(ax, x, y, area, *, hollow=False, zorder=4):
    """One mark of a map or its legend: white halo below, opaque circle with a thin dark line above."""
    line = 1.1 if hollow else 0.6
    ax.scatter([x], [y], s=(math.sqrt(area) + line + 2 * HALO_PT) ** 2, c='white', linewidths=0, zorder=zorder)
    ax.scatter([x], [y], s=area, c='white' if hollow else MARKER, edgecolors='black', linewidths=line,
               zorder=zorder + 5e-5)


def draw_map(width_cm, extent, *, tiles=None, boundary=None, lang='uk', points=(), empty=(),
             size_title='', empty_label='', boundary_label=''):
    """A map with everything that explains it in a strip below.

    ``points``: [(lon, lat, value)], filled circles by value. ``empty``:
    [(lon, lat)], small hollow circles: a device worked there, nothing recorded.
    """
    map_h = width_cm / MAP_ASPECT
    height = map_h + STRIP_CM
    fig = _figure(width_cm, height)
    inset = 0.02            # cm, keeps the frame line inside the picture
    ax = fig.add_axes([inset / width_cm, STRIP_CM / height, 1 - 2 * inset / width_cm,
                       (map_h - inset) / height])
    ax.set_xlim(extent[0], extent[1])
    ax.set_ylim(extent[2], extent[3])
    ax.set_aspect('auto')            # the frame has the shape of the extent
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_linewidth(AXIS_LW)
        spine.set_color(INK)
    points, empty = _merge_places(points, empty, extent, width_cm)
    vmax = max([v for *_p, v in points], default=0) or 1
    attributed, places, elements = False, [], None
    if tiles is not None:
        elements = _context_elements(extent, tiles)
        if elements:
            places, attributed = _draw_context(ax, elements, extent), True
        else:
            attributed = _basemap(ax, extent, tiles)
    has_boundary = boundary is not None and not boundary.is_empty
    if has_boundary:
        _boundary(ax, boundary, fill=bool(elements) or not attributed)
    if places:
        _draw_places(fig, ax, places, [(lon, lat, marker_areas([v], vmax)[0]) for lon, lat, v in points]
                     + [(lon, lat, MARKER_MIN) for lon, lat in empty],
                     boundary if has_boundary else None, lang)
    # Large circles first, hollow ones next, the smallest on top, so that no point hides another.
    # Each mark lies above the halo of the one before.
    marks = [(4 if area > 2 * MARKER_MIN else 6, area, lon, lat, False) for lon, lat, area in
             ((lon, lat, marker_areas([v], vmax)[0]) for lon, lat, v in points)]
    marks += [(5, MARKER_MIN, lon, lat, True) for lon, lat in empty]
    for k, (level, area, lon, lat, hollow) in enumerate(sorted(marks, key=lambda m: (m[0], -m[1]))):
        _circle(ax, *rk.to_mercator(lon, lat), area, hollow=hollow, zorder=level + k * 1e-4)
    _strip(fig, width_cm, height, extent, lang=lang, vmax=vmax if points else None,
           size_title=size_title, empty_label=empty_label if empty else '',
           boundary_label=boundary_label if has_boundary else '', attributed=attributed)
    return _png(fig, colour=True)


def _strip(fig, width_cm, height_cm, extent, *, lang, vmax, size_title, empty_label, boundary_label, attributed):
    """Legend on the left, scale bar and north arrow on the right, in centimetres of the page."""
    ax = fig.add_axes([0, 0, 1, STRIP_CM / height_cm])
    ax.set_xlim(0, width_cm)
    ax.set_ylim(0, STRIP_CM)
    ax.axis('off')
    renderer = fig.canvas.get_renderer()
    small = _font(SMALL_PT)

    def write(x, y, text, **kw):
        kw.setdefault('va', 'center')
        item = ax.text(x, y, text, fontproperties=small, color=INK, **kw)
        return x + item.get_window_extent(renderer).width / fig.dpi * 2.54

    # First line: circle sizes and hollow circles. Second line: boundary.
    first, second = 0.92, 0.36
    x = 0.1
    if vmax is not None:
        x = write(x, first, size_title) + 0.28
        for value in legend_values(vmax):
            area = marker_areas([value], vmax)[0]
            radius = math.sqrt(area / math.pi) / 72 * 2.54
            _circle(ax, x + radius, first, area)
            x = write(x + 2 * radius + 0.08, first, number(value, lang)) + 0.28
    x = 0.1
    if empty_label:
        _circle(ax, x + 0.09, second, MARKER_MIN, hollow=True)
        x = write(x + 0.28, second, empty_label) + 0.45
    if boundary_label:
        ax.plot([x, x + 0.6], [second, second], color='black', linewidth=1.4)
        write(x + 0.7, second, boundary_label)

    # Scale bar: true length at the latitude of the map centre.
    cy = (extent[2] + extent[3]) / 2
    lat = 2 * math.atan(math.exp(cy * math.pi / rk.WEB_MERCATOR_HALF)) - math.pi / 2
    true_width = (extent[1] - extent[0]) * math.cos(lat)
    length = _scale_length(true_width)
    bar = length / true_width * width_cm
    right = width_cm - 0.75
    left = right - bar
    ax.plot([left, left, right, right], [first - 0.02, first - 0.12, first - 0.12, first - 0.02], color=INK,
            linewidth=1.0, solid_joinstyle='miter')
    km = length >= 1000
    unit = ('km' if km else 'm') if lang == 'en' else ('км' if km else 'м')
    write((left + right) / 2, first + 0.12, f'{number(length / 1000 if km else length, lang)} {unit}',
          ha='center')
    ax.annotate('', xy=(width_cm - 0.3, first + 0.02), xytext=(width_cm - 0.3, first - 0.34),
                arrowprops=dict(arrowstyle='-|>,head_width=0.14,head_length=0.3', color=INK, linewidth=0.9,
                                shrinkA=0, shrinkB=0))
    write(width_cm - 0.3, first + 0.17, 'N' if lang == 'en' else 'Пн', ha='center')
    if attributed:
        ax.text(width_cm - 0.1, 0.14, rk.OSM_ATTRIBUTION, ha='right', va='center', color=MUTED,
                fontproperties=_font(5.5))


# ─── Charts ───────────────────────────────────────────────────────────────────

def bars_by_name(labels, values, xlabel, lang='uk'):
    """Horizontal bars, longest names included, the value at the end of each bar."""
    n = max(len(labels), 1)
    fig = _figure(WIDTH_CM, 1.3 + 0.52 * n, layout='constrained')
    ax = fig.add_subplot(111)
    pos = list(range(len(labels)))[::-1]
    ax.barh(pos, values, color=SPECIES, height=0.68)
    ax.set_yticks(pos)
    ax.set_yticklabels(['\n'.join(textwrap.wrap(s, 38)[:2]) for s in labels])
    ax.set_ylim(-0.6, n - 0.4)
    ax.set_xlim(0, (max(values, default=0) or 1) * 1.08)
    _axes_style(ax, lang, grid='x', integer=True)
    ax.tick_params(axis='y', length=0)
    for label in ax.get_yticklabels():
        label.set_fontproperties(_font(FONT_PT))
    for p, v in zip(pos, values):
        ax.annotate(number(v, lang), (v, p), xytext=(3, 0), textcoords='offset points', va='center_baseline',
                    fontproperties=_font(SMALL_PT), color=INK)
    ax.set_xlabel(xlabel, fontproperties=_font(FONT_PT), color=INK)
    return _png(fig)


def _thin_labels(labels, room):
    """At most ``room`` labels, evenly spaced from the first one."""
    step = max(1, math.ceil(len(labels) / room))
    return [s if i % step == 0 else '' for i, s in enumerate(labels)]


def _no_data_handle(text):
    from matplotlib.patches import Patch
    return Patch(facecolor=NO_DATA_FILL, edgecolor=NO_DATA_HATCH, hatch='////', linewidth=0.4, label=text)


def effort_by_month(labels, values, ylabel, no_data_label, lang='uk'):
    """Work of the devices by month, with the number over each bar while there is room."""
    fig = _figure(WIDTH_CM, 5.6, layout='constrained')
    ax = fig.add_subplot(111)
    x = list(range(len(labels)))
    ax.bar(x, values, color=EFFORT, width=0.72, zorder=2)
    idle = [i for i, v in enumerate(values) if not v]
    _no_data(ax, idle)
    ax.set_xticks(x)
    ax.set_xticklabels(_thin_labels(labels, 14))
    ax.set_xlim(-0.5, max(len(labels), 1) - 0.5)
    _top(ax, values)
    _axes_style(ax, lang, integer=True)
    if len(labels) <= 18:
        for i, v in enumerate(values):
            if v:
                ax.annotate(number(v, lang), (i, v), xytext=(0, 2), textcoords='offset points', ha='center',
                            fontproperties=_font(SMALL_PT), color=INK)
    ax.set_ylabel(ylabel, fontproperties=_font(FONT_PT), color=INK)
    if idle:
        _legend_below(fig, [_no_data_handle(no_data_label)])
    return _png(fig)


def _grid(n):
    """Figure and axes of ``n`` panels in two columns; every panel has the same size in every figure."""
    rows = (n + COLUMNS - 1) // COLUMNS
    fig = _figure(WIDTH_CM, PANEL_CM * rows + 0.9, layout='constrained')
    fig.get_layout_engine().set(w_pad=0.05, h_pad=0.05, wspace=0.03, hspace=0.05)
    axes = [fig.add_subplot(rows, COLUMNS, i + 1) for i in range(n)]
    if n == 1:                   # a lone panel keeps the width of the others
        fig.add_subplot(rows, COLUMNS, 2).axis('off')
    return fig, axes


def panels_by_month(panels, labels, ylabel, no_data_label, lang='uk'):
    """One panel per species, bars by month. ``panels``: [(title, values)], None = no devices."""
    fig, axes = _grid(len(panels))
    x = list(range(len(labels)))
    any_idle = False
    for ax, (title, values) in zip(axes, panels):
        ax.bar(x, [v or 0 for v in values], color=SPECIES, width=0.72, zorder=2)
        idle = [i for i, v in enumerate(values) if v is None]
        any_idle = any_idle or bool(idle)
        _no_data(ax, idle)
        ax.set_xticks(x)
        ax.set_xticklabels(_thin_labels(labels, 12 if len(labels) <= 12 else 7))
        ax.set_xlim(-0.5, len(labels) - 0.5)
        _top(ax, values)
        _axes_style(ax, lang)
        _panel_title(ax, title)
    _axis_name(fig, ylabel)
    if any_idle:
        _legend_below(fig, [_no_data_handle(no_data_label)])
    return _png(fig)


def _hour_ticks(ax):
    """Bars stand between the hours: the bar of 5 covers 5:00 to 6:00."""
    ax.set_xticks([0, 6, 12, 18, 24])
    ax.set_xlim(0, 24)


def panels_by_hour(panels, xlabel, ylabel, lang='uk'):
    """One panel per species, 24 bars. ``panels``: [(title, 24 values)]."""
    fig, axes = _grid(len(panels))
    for ax, (title, values) in zip(axes, panels):
        ax.bar(range(24), [v or 0 for v in values], color=SPECIES, width=0.86, align='edge', zorder=2)
        _hour_ticks(ax)
        _top(ax, values)
        _axes_style(ax, lang)
        _panel_title(ax, title)
    _axis_name(fig, ylabel)
    _axis_name(fig, xlabel, 'x')
    return _png(fig)


def panels_by_year(panels, years, ylabel, texts, lang='uk'):
    """One panel per species, the rate of each year with its interval.

    ``years``: [(label, low effort?)], the last one is the report year.
    ``panels``: [(title, [(rate, low, high) or None])]; None = no monitoring, the
    line is broken there. ``texts``: report_year, past_years, low_effort, interval.
    """
    from matplotlib.lines import Line2D
    fig, axes = _grid(len(panels))
    x = list(range(len(years)))
    last = len(years) - 1
    for ax, (title, cells) in zip(axes, panels):
        rates = [c[0] if c and c[0] is not None else float('nan') for c in cells]
        ax.plot(x, rates, color=PAST, linewidth=1.0, zorder=2)
        highs = []
        for k, cell in enumerate(cells):
            if not cell or cell[0] is None:
                continue
            rate, low, high = cell
            color = SPECIES if k == last else PAST
            if low is not None and high is not None:
                highs.append(high)
                ax.errorbar([k], [rate], yerr=[[max(rate - low, 0)], [max(high - rate, 0)]], fmt='none',
                            ecolor=color, elinewidth=1.1, capsize=2.2, capthick=1.1, zorder=3)
            ax.plot([k], [rate], marker='o', markersize=5 if k == last else 4.4, color=color, zorder=4,
                    markerfacecolor='white' if years[k][1] else color, markeredgewidth=1.1, clip_on=False)
        ax.set_xticks(x)
        ax.set_xticklabels(_thin_labels([label for label, _low in years], 8))
        ax.set_xlim(-0.5, last + 0.5)
        _top(ax, rates + highs)
        _axes_style(ax, lang)
        _panel_title(ax, title)
    _axis_name(fig, ylabel)
    handles = [Line2D([], [], color=SPECIES, marker='o', markersize=5, linestyle='none',
                      label=texts['report_year']),
               Line2D([], [], color=PAST, marker='o', markersize=4.4, linewidth=1.0, label=texts['past_years'])]
    if any(low for _label, low in years):
        handles.append(Line2D([], [], color=PAST, marker='o', markersize=4.4, linestyle='none',
                              markerfacecolor='white', markeredgewidth=1.1, label=texts['low_effort']))
    handles.append(Line2D([], [], color=INK, marker='|', markersize=9, markeredgewidth=1.1, linestyle='none',
                          label=texts['interval']))
    _legend_below(fig, handles)
    return _png(fig)


def activity_matrix(rows, month_labels, weekday_labels, texts, no_data_label, lang='uk'):
    """People, vehicles, dogs …: a row per group; columns by month, by weekday and by hour.

    ``rows``: [(title, by month (None = no devices), by weekday, by hour)].
    ``texts``: share (y of the first two columns), series (y of the third),
    month, weekday, hour (names of the columns).
    """
    n = len(rows)
    fig = _figure(WIDTH_CM, 3.0 * n + 1.2, layout='constrained')
    fig.get_layout_engine().set(w_pad=0.05, h_pad=0.04, wspace=0.03, hspace=0.04)
    grid = fig.add_gridspec(n, 3, width_ratios=(1.8, 1, 1.1))
    any_idle = False
    for i, (title, by_month, by_weekday, by_hour) in enumerate(rows):
        axes = [fig.add_subplot(grid[i, k]) for k in range(3)]
        x = list(range(len(month_labels)))
        idle = [k for k, v in enumerate(by_month) if v is None]
        any_idle = any_idle or bool(idle)
        axes[0].bar(x, [v or 0 for v in by_month], color=SPECIES, width=0.72, zorder=2)
        _no_data(axes[0], idle)
        axes[0].set_xticks(x)
        axes[0].set_xticklabels(_thin_labels(month_labels, 12 if len(month_labels) <= 12 else 6))
        axes[0].set_xlim(-0.5, len(x) - 0.5)
        axes[1].bar(range(7), [v or 0 for v in by_weekday], color=SPECIES, width=0.72, zorder=2)
        axes[1].set_xticks(range(7))
        axes[1].set_xticklabels(weekday_labels)
        axes[2].bar(range(24), by_hour, color=SPECIES, width=0.86, align='edge', zorder=2)
        _hour_ticks(axes[2])
        for ax, values, key in zip(axes, (by_month, by_weekday, by_hour), ('share', 'share', 'series')):
            _top(ax, values)
            _axes_style(ax, lang, integer=key == 'series')
            if ax is not axes[1]:
                ax.set_ylabel(texts[key], fontproperties=_font(SMALL_PT), color=INK)
        _panel_title(axes[0], title)
        if i == n - 1:
            for ax, key in zip(axes, ('month', 'weekday', 'hour')):
                ax.set_xlabel(texts[key], fontproperties=_font(FONT_PT), color=INK)
    fig.align_ylabels()
    if any_idle:
        _legend_below(fig, [_no_data_handle(no_data_label)])
    return _png(fig)
