#!/usr/bin/env python3
"""Add the naira sign, a check mark and "almost equal" to the app's fonts.

Figtree, the app's font, ships without the naira sign (U+20A6), the check mark
(U+2713, beside a verified account name) or "almost equal" (U+2248, in the
exchange rates). Without them each one is drawn in whatever font the phone
falls back to: a different weight, height and baseline from the text beside it,
and a different shape on each phone maker's system font.

This writes a copy of each font file the app loads into assets/fonts/, with
three glyphs added, each measured from the font itself so it matches the
weight in every file:
  - naira: the font's own capital N, crossed by two bars from its equals sign;
  - check: a stroke as thick as the font's own l, as tall as its capitals;
  - almost equal: two waves on the bars of its equals sign, as thick as them.
Nothing else in the font is changed.

The fonts are under the SIL Open Font License 1.1 (assets/fonts/README.md).

Run from the repository root after `npm ci`:  python3 scripts/build-app-fonts.py
"""
import math
from pathlib import Path

from fontTools.pens.recordingPen import DecomposingRecordingPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'assets' / 'fonts'
NAIRA, CHECK, ALMOST_EQUAL = 0x20A6, 0x2713, 0x2248
OVERLAP_SIMPLE = 0x40
BAR_WEIGHT = 0.72     # naira bar thickness, as a share of the equals sign's
CHECK_WEIGHT = 0.92   # check stroke, as a share of the l's stem
WAVE_WEIGHT = 0.9     # wave stroke of almost equal, as a share of the equals bars
WAVE_POINTS = 48      # points along each wave

# The font files lib/theme.tsx loads.
SOURCES = [
    'figtree/400Regular/Figtree_400Regular.ttf',
    'figtree/500Medium/Figtree_500Medium.ttf',
    'figtree/600SemiBold/Figtree_600SemiBold.ttf',
    'figtree/700Bold/Figtree_700Bold.ttf',
    'figtree/800ExtraBold/Figtree_800ExtraBold.ttf',
]


def signed_area(points):
    return sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(points, points[1:] + points[:1])) / 2


def contours(glyph, glyf):
    coordinates, ends, _ = glyph.getCoordinates(glyf)
    start = 0
    for end in ends:
        yield [tuple(point) for point in coordinates[start:end + 1]]
        start = end + 1


def add_naira(font):
    cmap = font.getBestCmap()
    glyf, hmtx = font['glyf'], font['hmtx']
    n_name, equal_name = cmap[ord('N')], cmap[ord('=')]
    n, equal = glyf[n_name], glyf[equal_name]
    if n.isComposite() or n.numberOfContours != 1 or equal.isComposite() or equal.numberOfContours != 2:
        raise ValueError('unexpected N or = outline')
    upm = font['head'].unitsPerEm
    advance_n, lsb_n = hmtx[n_name]
    rsb_n = advance_n - n.xMax

    # Bar thickness and the gap between the bars come from the equals sign,
    # centred on the capital height.
    bars = sorted((min(y for _, y in c), max(y for _, y in c)) for c in contours(equal, glyf))
    (low0, low1), (high0, high1) = bars
    shift = n.yMax / 2 - (low0 + high1) / 2
    # A little thinner than the equals sign, so the bars and the diagonal do not
    # close up into one dark block in the heavy weights at small sizes.
    trim = (low1 - low0) * (1 - BAR_WEIGHT) / 2
    low0, low1, high0, high1 = low0 + trim, low1 - trim, high0 + trim, high1 - trim
    overhang = round(upm * 0.055)          # how far the bars pass each stem
    side = max(round(upm * 0.02), min(lsb_n, rsb_n) - overhang)   # side bearing of the bars
    dx = side + overhang - n.xMin          # move the N right to make room
    x0, x1 = side, side + overhang + (n.xMax - n.xMin) + overhang
    advance = x1 + side

    pen = TTGlyphPen(None)
    recorded = DecomposingRecordingPen(font.getGlyphSet())
    font.getGlyphSet()[n_name].draw(recorded)
    recorded.replay(TransformPen(pen, (1, 0, 0, 1, dx, 0)))
    clockwise = signed_area(next(contours(n, glyf))) < 0
    for y0, y1 in ((low0 + shift, low1 + shift), (high0 + shift, high1 + shift)):
        y0, y1 = round(y0), round(y1)
        box = [(x0, y0), (x0, y1), (x1, y1), (x1, y0)]      # clockwise
        if not clockwise:
            box.reverse()
        pen.moveTo(box[0])
        for point in box[1:]:
            pen.lineTo(point)
        pen.closePath()
    glyph = pen.glyph()
    glyph.flags[0] |= OVERLAP_SIMPLE       # the bars cross the stems on purpose
    glyph.recalcBounds(glyf)
    register(font, NAIRA, 'naira', glyph, advance, 33)    # Currency Symbols


def register(font, codepoint, name, glyph, advance, unicode_range_bit):
    glyf, hmtx = font['glyf'], font['hmtx']
    if codepoint in font.getBestCmap():
        raise ValueError(f'font already has U+{codepoint:04X}')
    font.setGlyphOrder(font.getGlyphOrder() + [name])
    glyf[name] = glyph
    hmtx[name] = (advance, glyph.xMin)
    for table in font['cmap'].tables:
        if table.isUnicode():
            table.cmap[codepoint] = name
    # Device metrics caches would be stale for the new glyph.
    for tag in ('hdmx', 'LTSH', 'VDMX'):
        if tag in font:
            del font[tag]
    os2 = font['OS/2']
    attr = f'ulUnicodeRange{unicode_range_bit // 32 + 1}'
    setattr(os2, attr, getattr(os2, attr) | 1 << (unicode_range_bit % 32))


def outer_clockwise(font):
    # Outer contours turn the same way as the font's own N.
    glyf = font['glyf']
    n = glyf[font.getBestCmap()[ord('N')]]
    return signed_area(next(contours(n, glyf))) < 0


def polygon_glyph(polygons, clockwise):
    pen = TTGlyphPen(None)
    for points in polygons:
        points = [(round(x), round(y)) for x, y in points]
        if (signed_area(points) < 0) != clockwise:
            points.reverse()
        pen.moveTo(points[0])
        for point in points[1:]:
            pen.lineTo(point)
        pen.closePath()
    return pen.glyph()


def offset_line(p, q, h):
    # The line through p and q, moved h to its left.
    dx, dy = q[0] - p[0], q[1] - p[1]
    length = math.hypot(dx, dy)
    nx, ny = -dy / length * h, dx / length * h
    return (p[0] + nx, p[1] + ny), (q[0] + nx, q[1] + ny)


def intersect(a, b):
    (x1, y1), (x2, y2) = a
    (x3, y3), (x4, y4) = b
    d = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / d
    return x1 + t * (x2 - x1), y1 + t * (y2 - y1)


def add_check(font):
    cmap, glyf, hmtx = font.getBestCmap(), font['glyf'], font['hmtx']
    stem = glyf[cmap[ord('l')]]
    thickness = (stem.xMax - stem.xMin) * CHECK_WEIGHT
    cap = glyf[cmap[ord('H')]].yMax
    side = hmtx[cmap[ord('=')]][1]
    width = cap * 0.86
    a, b, c = (0, cap * 0.42), (width * 0.36, 0), (width, cap)
    # The mark is drawn, then scaled to stand exactly from the baseline to the
    # capital height; draw it thicker by the same factor so the stroke still
    # ends up as thick as asked.
    scale = 1
    for _ in range(4):
        h = thickness / scale / 2
        left = [offset_line(a, b, h), offset_line(b, c, h)]
        right = [offset_line(a, b, -h), offset_line(b, c, -h)]
        outline = [left[0][0], intersect(*left), left[1][1], right[1][1], intersect(*right), right[0][0]]
        xs, ys = [x for x, _ in outline], [y for _, y in outline]
        scale = cap / (max(ys) - min(ys))
    # Stand the mark on the baseline at the side bearing of the equals sign.
    outline = [((x - min(xs)) * scale + side, (y - min(ys)) * scale) for x, y in outline]
    glyph = polygon_glyph([outline], outer_clockwise(font))
    glyph.recalcBounds(glyf)
    register(font, CHECK, 'checkmark', glyph, glyph.xMax + side, 47)    # Dingbats


def add_almost_equal(font):
    cmap, glyf, hmtx = font.getBestCmap(), font['glyf'], font['hmtx']
    equal_name = cmap[ord('=')]
    equal = glyf[equal_name]
    bars = sorted((min(y for _, y in c), max(y for _, y in c)) for c in contours(equal, glyf))
    thickness = (bars[0][1] - bars[0][0]) * WAVE_WEIGHT
    x0, x1 = equal.xMin, equal.xMax
    amplitude = (x1 - x0) * 0.085
    h = thickness / 2
    waves = []
    for low, high in bars:
        middle = (low + high) / 2
        centre = [(x0 + (x1 - x0) * i / WAVE_POINTS,
                   middle + amplitude * math.sin(2 * math.pi * i / WAVE_POINTS))
                  for i in range(WAVE_POINTS + 1)]
        top, bottom = [], []
        for i, (x, y) in enumerate(centre):
            slope = 2 * math.pi * amplitude / (x1 - x0) * math.cos(2 * math.pi * i / WAVE_POINTS)
            length = math.hypot(1, slope)
            nx, ny = -slope / length * h, 1 / length * h
            top.append((x + nx, y + ny))
            bottom.append((x - nx, y - ny))
        waves.append(top + bottom[::-1])
    glyph = polygon_glyph(waves, outer_clockwise(font))
    glyph.recalcBounds(glyf)
    register(font, ALMOST_EQUAL, 'approxequal', glyph, hmtx[equal_name][0], 38)  # Mathematical Operators

def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for source in SOURCES:
        path = ROOT / 'node_modules' / '@expo-google-fonts' / source
        font = TTFont(path)
        add_naira(font)
        add_check(font)
        add_almost_equal(font)
        target = OUT / path.name
        font.save(target)
        saved = TTFont(target)
        added = {NAIRA: ('naira', 3), CHECK: ('checkmark', 1), ALMOST_EQUAL: ('approxequal', 2)}
        for codepoint, (name, count) in added.items():
            assert saved.getBestCmap()[codepoint] == name and saved['glyf'][name].numberOfContours == count
        print(f'{target.relative_to(ROOT)}  ' + '  '.join(
            f'{name} {saved["hmtx"][name][0]}' for name, _ in added.values()))


if __name__ == '__main__':
    main()
