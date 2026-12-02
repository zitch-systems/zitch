#!/usr/bin/env python3
"""Add a naira sign (U+20A6) to the app's fonts.

Manrope, Sora and DM Sans ship without the naira sign, so every amount in the
app drew its symbol in whatever font the phone falls back to: a different
weight, height and baseline from the digits beside it, and a different shape
on each phone maker's system font.

This writes a copy of each font file the app loads into assets/fonts/, with one
glyph added: the font's own capital N, crossed by two bars taken from the
font's own equals sign. Weight, height and baseline therefore match the digits
in every weight. Nothing else in the font is changed.

The fonts are under the SIL Open Font License 1.1 (assets/fonts/README.md).

Run from the repository root after `npm ci`:  python3 scripts/build-naira-fonts.py
"""
from pathlib import Path

from fontTools.pens.recordingPen import DecomposingRecordingPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'assets' / 'fonts'
NAIRA = 0x20A6
GLYPH = 'naira'
OVERLAP_SIMPLE = 0x40
BAR_WEIGHT = 0.72     # bar thickness, as a share of the equals sign's

# The font files lib/theme.tsx loads.
SOURCES = [
    'manrope/400Regular/Manrope_400Regular.ttf',
    'manrope/500Medium/Manrope_500Medium.ttf',
    'manrope/600SemiBold/Manrope_600SemiBold.ttf',
    'manrope/700Bold/Manrope_700Bold.ttf',
    'manrope/800ExtraBold/Manrope_800ExtraBold.ttf',
    'sora/600SemiBold/Sora_600SemiBold.ttf',
    'sora/700Bold/Sora_700Bold.ttf',
    'sora/800ExtraBold/Sora_800ExtraBold.ttf',
    'dm-sans/400Regular/DMSans_400Regular.ttf',
    'dm-sans/500Medium/DMSans_500Medium.ttf',
    'dm-sans/600SemiBold/DMSans_600SemiBold.ttf',
    'dm-sans/700Bold/DMSans_700Bold.ttf',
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
    if NAIRA in cmap:
        raise ValueError('font already has a naira sign')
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

    font.setGlyphOrder(font.getGlyphOrder() + [GLYPH])
    glyf[GLYPH] = glyph
    hmtx[GLYPH] = (advance, glyph.xMin)
    for table in font['cmap'].tables:
        if table.isUnicode():
            table.cmap[NAIRA] = GLYPH
    # Device metrics caches would be stale for the new glyph.
    for tag in ('hdmx', 'LTSH', 'VDMX'):
        if tag in font:
            del font[tag]
    # U+20A6 lies in the Currency Symbols range, bit 33 of ulUnicodeRange.
    font['OS/2'].ulUnicodeRange2 |= 1 << (33 - 32)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for source in SOURCES:
        path = ROOT / 'node_modules' / '@expo-google-fonts' / source
        font = TTFont(path)
        add_naira(font)
        target = OUT / path.name
        font.save(target)
        check = TTFont(target)
        assert check.getBestCmap()[NAIRA] == GLYPH and check['glyf'][GLYPH].numberOfContours == 3
        print(f'{target.relative_to(ROOT)}  advance {check["hmtx"][GLYPH][0]}')


if __name__ == '__main__':
    main()
