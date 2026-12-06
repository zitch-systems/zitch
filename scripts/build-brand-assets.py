#!/usr/bin/env python3
"""Cut every Zitch logo file from the coil master.

The Zitch logo is the coil: the ribbon Z at rest, the pose the in-app loader
settles on. scripts/render-coil-logo.cjs draws it once, large, into
assets/brand-source/zitch-coil-master.png; this script derives the app icon,
adaptive and themed icons, splash, favicons, badges and transparent marks for
the app, the website (landing/), the admin console and the portal from that one
file, so no copy of the retired ribbon mark can survive in any of them.

Every file keeps its path, pixel size and colour mode, so no page, stylesheet or
app screen that shows it has to change.

    python3 scripts/build-brand-assets.py           # rewrite every asset
    python3 scripts/build-brand-assets.py --check   # fail if any is stale

Needs Pillow.
"""
import argparse
import io
import pathlib
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = pathlib.Path(__file__).resolve().parent.parent
MASTER = ROOT / "assets" / "brand-source" / "zitch-coil-master.png"

NAVY = (3, 48, 76)              # #03304C: splash, adaptive background, badge disc
TOP = (17, 101, 122)            # the icon's lit top edge (the previous icon's palette)
BOTTOM = (2, 24, 36)            # and its deep bottom


def coil(height):
    """The master, resized to `height` px tall."""
    master = Image.open(MASTER).convert("RGBA")
    width = round(master.width * height / master.height)
    return master.resize((width, height), Image.LANCZOS)


def tile(size):
    """The icon ground: a deep teal-navy fall with a soft glow up top."""
    w = h = size
    ground = Image.new("RGB", (w, h))
    px = ground.load()
    for y in range(h):
        t = y / (h - 1)
        for x in range(w):
            # vertical fall, lifted by a wide glow centred above the middle
            dx, dy = (x - w * 0.5) / w, (y - h * 0.32) / h
            glow = max(0.0, 1 - (dx * dx + dy * dy) / 0.28) ** 2 * 0.32
            c = [TOP[i] + (BOTTOM[i] - TOP[i]) * (t ** 1.15) for i in range(3)]
            c = [c[i] + (64 - c[i] * 0.5) * glow if i else c[i] + 6 * glow for i in range(3)]
            px[x, y] = tuple(max(0, min(255, round(v))) for v in c)
    return ground.convert("RGBA")


def place(canvas, mark, cx=0.5, cy=0.5, shadow=0.0):
    """Centre `mark` on `canvas`; an optional soft drop shadow gives it depth."""
    x = round(canvas.width * cx - mark.width / 2)
    y = round(canvas.height * cy - mark.height / 2)
    if shadow:
        blur = max(1, round(mark.height * 0.035))
        a = mark.getchannel("A").point(lambda v: round(v * shadow))
        shade = Image.new("RGBA", mark.size, (0, 0, 0, 0))
        shade.putalpha(a)
        pad = blur * 3
        layer = Image.new("RGBA", (mark.width + pad * 2, mark.height + pad * 2), (0, 0, 0, 0))
        layer.alpha_composite(shade, (pad, pad))
        layer = layer.filter(ImageFilter.GaussianBlur(blur))
        canvas.alpha_composite(layer, (x - pad, y - pad + round(mark.height * 0.03)))
    canvas.alpha_composite(mark, (x, y))
    return canvas


def icon(size, fill=0.60):
    """Full-bleed square icon: the coil on the teal-navy ground."""
    return place(tile(size), coil(round(size * fill)), cy=0.5, shadow=0.45)


def transparent_mark(width, height):
    """The coil alone, contained in a width×height transparent box."""
    master = Image.open(MASTER)
    scale = min(width / master.width, height / master.height)
    mark = coil(round(master.height * scale))
    if mark.width > width:  # rounding guard
        mark = mark.resize((width, round(mark.height * width / mark.width)), Image.LANCZOS)
    return place(Image.new("RGBA", (width, height), (0, 0, 0, 0)), mark)


def badge(size, ground=None):
    """The coil on a navy disc; transparent outside the disc unless `ground` is given."""
    scale = 4
    big = size * scale
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, big - 1, big - 1), fill=255)
    mask = mask.resize((size, size), Image.LANCZOS)
    disc = Image.new("RGBA", (size, size), NAVY + (255,))
    disc.putalpha(mask)
    canvas = Image.new("RGBA", (size, size), (ground or (0, 0, 0)) + ((255,) if ground else (0,)))
    if ground:
        # a light contact shadow under the disc, as on a card
        sh = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        sh.putalpha(mask.point(lambda v: round(v * 0.18)))
        sh = sh.filter(ImageFilter.GaussianBlur(size * 0.02))
        canvas.alpha_composite(sh, (0, round(size * 0.01)))
        inner = round(size * 0.92)
        disc = disc.resize((inner, inner), Image.LANCZOS)
        canvas.alpha_composite(disc, ((size - inner) // 2, (size - inner) // 2))
        return place(canvas, coil(round(inner * 0.62)))
    canvas.alpha_composite(disc)
    return place(canvas, coil(round(size * 0.62)))


def adaptive(size=1024):
    """Android adaptive icon: navy ground baked in, coil inside the 66/108 safe circle."""
    canvas = Image.new("RGBA", (size, size), NAVY + (255,))
    canvas = Image.alpha_composite(canvas, tile(size))
    return place(canvas, coil(round(size * 0.45)), shadow=0.45)


def monochrome(size=1024):
    """Android 13 themed icon: one colour, shape carried by alpha.

    The ribbon's lit outside is solid; its shaded inside face is kept at partial
    alpha so the turn still reads when the system tints it."""
    mark = coil(round(size * 0.45))
    r, g, b, a = mark.split()
    lum = Image.merge("RGB", (r, g, b)).convert("L")
    weight = lum.point(lambda v: round(255 * min(1.0, 0.35 + v / 200)))
    alpha = ImageChops.multiply(a, weight)
    white = Image.new("RGBA", mark.size, (255, 255, 255, 0))
    white.putalpha(alpha)
    return place(Image.new("RGBA", (size, size), (255, 255, 255, 0)), white)


def splash(size=1024):
    """Splash image: the coil alone; app.json paints the navy behind it."""
    return place(Image.new("RGBA", (size, size), (0, 0, 0, 0)), coil(round(size * 0.52)))


def to_mode(image, mode):
    if mode == "RGB":
        return image.convert("RGB")
    return image


MARK = (818, 1125)

# path -> (builder, output mode). Sizes and modes are the files' existing ones.
ASSETS = {
    # app (Expo)
    "assets/icon.png": (lambda: icon(1024), "RGB"),
    "assets/adaptive-icon.png": (adaptive, "RGBA"),
    "assets/adaptive-icon-mono.png": (monochrome, "RGBA"),
    "assets/splash-icon.png": (splash, "RGBA"),
    "assets/favicon.png": (lambda: icon(196, 0.66), "RGB"),
    "assets/images/zitch-mark.png": (lambda: transparent_mark(*MARK), "RGBA"),
    "assets/images/zitch-badge.png": (lambda: badge(512), "RGBA"),
    "assets/images/logo.png": (lambda: transparent_mark(372, 512), "RGBA"),
    "assets/images/logo1.png": (lambda: transparent_mark(372, 512), "RGBA"),
    "assets/images/logo-small.png": (lambda: transparent_mark(372, 512), "RGBA"),
    # website (landing/, served at zitch.ng; emails load zitch-icon.png from it)
    "landing/assets/brand/zitch-icon.png": (lambda: icon(512), "RGB"),
    "landing/assets/brand/zitch-icon-64.png": (lambda: icon(64, 0.68), "RGB"),
    "landing/assets/brand/zitch-badge.png": (lambda: badge(512), "RGBA"),
    "landing/assets/brand/zitch-mark.png": (lambda: transparent_mark(*MARK), "RGBA"),
    "landing/assets/brand/zitch-ribbon2.png": (lambda: transparent_mark(*MARK), "RGBA"),
    "landing/assets/landing-v2/apple-touch-180.png": (lambda: icon(180, 0.62), "RGBA"),
    "landing/assets/landing-v2/favicon-48.png": (lambda: icon(48, 0.70), "RGBA"),
    "landing/assets/landing-v2/logo-96.webp": (lambda: icon(96, 0.66), "RGB"),
    "landing/assets/landing-v2/ribbon-l.webp": (lambda: transparent_mark(*MARK), "RGBA"),
    "landing/assets/landing-v2/ribbon-s.webp": (lambda: transparent_mark(87, 120), "RGBA"),
    "landing/uploads/zitch-logo.png": (lambda: icon(256, 0.64), "RGBA"),
    # admin console and customer portal (Django static)
    "backend/console/static/console/assets/brand/zitch-badge.png": (lambda: badge(1254, ground=(253, 253, 254)), "RGB"),
    "backend/console/static/console/assets/brand/zitch-mark.png": (lambda: transparent_mark(549, 743), "RGBA"),
    "backend/console/static/console/assets/brand/zitch-ribbon2.png": (lambda: transparent_mark(*MARK), "RGBA"),
    "backend/portal/static/portal/assets/brand/zitch-badge.png": (lambda: badge(512), "RGBA"),
    "backend/portal/static/portal/assets/brand/zitch-mark.png": (lambda: transparent_mark(*MARK), "RGBA"),
    "backend/portal/static/portal/assets/brand/zitch-ribbon2.png": (lambda: transparent_mark(*MARK), "RGBA"),
}


def encode(path, image):
    buffer = io.BytesIO()
    if path.endswith(".webp"):
        image.save(buffer, "WEBP", quality=92, method=6)
    else:
        image.save(buffer, "PNG", optimize=True)
    return buffer.getvalue()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="exit non-zero if any asset is stale")
    args = parser.parse_args()
    stale = []
    for rel, (build, mode) in ASSETS.items():
        target = ROOT / rel
        data = encode(rel, to_mode(build(), mode))
        if args.check:
            if not target.exists() or target.read_bytes() != data:
                stale.append(rel)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        print(f"wrote {rel}")
    if stale:
        print("stale brand assets — run scripts/build-brand-assets.py:\n  " + "\n  ".join(stale))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
