"""Writes src/brand/logo-art.ts: the PostHog logomark as terminal cells, 5 lines tall.

Run it from hog/ with the repo's Python, which has Pillow:

    python scripts/build-logo.py

It downloads the gradient logomark from brand.posthog.com. Each cell is a quadrant block character
with a foreground and a background color, or null for the terminal's own. A quadrant cell holds
2x2 pixels and two colors, so every cell picks the split of its pixels into two groups that loses
the least color, then the quadrant glyph that draws that split.

- light: the logomark in its own colors, for a light terminal.
- dark: the same shape in creams, for a dark terminal, where the black head would vanish. Each column
  gets its own band of cream, lighter from left to right like blue, orange and yellow, and keeps its
  facets by mapping the original lightness into that band. The head is the lightest cream.
"""

import io
import sys
import json
import math
import urllib.request
from pathlib import Path

from PIL import Image

SOURCE = "https://brand.posthog.com/logo/posthog-logomark.png"
OUTPUT = Path(__file__).resolve().parent.parent / "src" / "brand" / "logo-art.ts"

LINES = 5
# The snout is a pixel or two at this size, and it only reads as a point when the row with its tip
# reaches past the chin below it. Where the grid falls decides that: these offsets, in pixel rows
# and columns, keep it pointed.
SPACE_BELOW, SHIFT_RIGHT = 0.125, 0.5
CUTOFF = 128

QUADRANTS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█"
COLUMN_ENDS = [332, 680, 1031]  # source x where the blue, orange and yellow columns end
BANDS = [  # (top-left facet, bottom-right facet) for each column
    ((0xB5, 0xB7, 0xAD), (0x86, 0x88, 0x7E)),
    ((0xC4, 0xC6, 0xBC), (0x96, 0x98, 0x8E)),
    ((0xD2, 0xD3, 0xCC), (0xA6, 0xA8, 0x9E)),
]
HEAD = ((0xFD, 0xFD, 0xF8), (0xEE, 0xEF, 0xE9))


def lum(c):
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def mix(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def column_of(x):
    return next(i for i, end in enumerate(COLUMN_ENDS) if x < end)


def cream(im):
    src = im.load()
    ranges = [[math.inf, -math.inf] for _ in COLUMN_ENDS]
    for y in range(0, im.height, 3):
        for x in range(0, COLUMN_ENDS[-1], 3):
            r, g, b, a = src[x, y]
            if a >= 250:
                low_high = ranges[column_of(x)]
                low_high[0] = min(low_high[0], lum((r, g, b)))
                low_high[1] = max(low_high[1], lum((r, g, b)))
    out = Image.new("RGBA", im.size)
    dst = out.load()
    if dst is None:
        raise RuntimeError("Pillow couldn't open the image's pixels")
    for y in range(im.height):
        for x in range(im.width):
            r, g, b, a = src[x, y]
            if not a:
                continue
            # The head is near black. Everything else left of its edge is a column.
            if x < COLUMN_ENDS[-1] and max(r, g, b) > 60:
                low, high = ranges[column_of(x)]
                t = 1 - min(1, max(0, (lum((r, g, b)) - low) / (high - low)))
                dst[x, y] = (*mix(*BANDS[column_of(x)], t), a)
            else:
                dst[x, y] = (*mix(*HEAD, y / im.height), a)
    return out


def sample(src, size, x0, y0, w, h, steps=12):
    """Coverage averaged over the pixel's area, and the color of its most central solid point. Taking
    the color from one point, not the average, keeps a pixel on a column boundary from blending both."""
    covered, total, best = 0, 0, None
    for b in range(steps):
        for a in range(steps):
            x = int(x0 + (a + 0.5) * w / steps)
            y = int(y0 + (b + 0.5) * h / steps)
            total += 1
            if not (0 <= x < size[0] and 0 <= y < size[1]):
                continue
            r, g, bl, al = src[x, y]
            covered += al
            if al >= 250:
                d = (a - steps / 2 + 0.5) ** 2 + (b - steps / 2 + 0.5) ** 2
                if best is None or d < best[0]:
                    best = (d, (r, g, bl))
    return (*(best[1] if best else (0, 0, 0)), covered / total)


def mean(colors):
    return tuple(round(sum(c[k] for c in colors) / len(colors)) for k in range(3))


def dominant(colors):
    """The average of the largest group of similar colors, so a cell that touches two columns takes
    one column's color instead of a blend of both."""
    groups = []
    for c in colors:
        for group in groups:
            if sum((c[k] - group[0][k]) ** 2 for k in range(3)) < 40**2:
                group.append(c)
                break
        else:
            groups.append([c])
    return mean(max(groups, key=len))


def sse(colors, m):
    return sum(sum((c[k] - m[k]) ** 2 for k in range(3)) for c in colors)


def hexc(c):
    return "#{:02x}{:02x}{:02x}".format(*c)


def cell(subs):
    filled = [i for i, s in enumerate(subs) if s[3]]
    if not filled:
        return [" ", None, None]
    colors = [s[:3] for s in subs]
    if len(filled) < 4:
        return [QUADRANTS[sum(1 << i for i in filled)], hexc(dominant([colors[i] for i in filled])), None]
    whole = mean(colors)
    best = (sse(colors, whole), 0, whole, whole)
    for bits in range(1, 8):
        a = [colors[i] for i in range(4) if bits >> i & 1]
        b = [colors[i] for i in range(4) if not bits >> i & 1]
        ma, mb = mean(a), mean(b)
        err = sse(a, ma) + sse(b, mb)
        if err < best[0] - 1:
            best = (err, bits, ma, mb)
    _, bits, ma, mb = best
    if bits == 0:
        return [" ", None, hexc(whole)]
    return [QUADRANTS[bits], hexc(ma), hexc(mb)]


def cells(im):
    sy = im.height / (LINES * 2 - SPACE_BELOW)
    sx = sy / 2  # a quadrant pixel is half a cell wide and half a cell tall, so about square
    cols = math.ceil((im.width + SHIFT_RIGHT * sx) / sx)
    cols += cols % 2
    src = im.load()
    out = []
    for ly in range(LINES):
        row = []
        for cx in range(cols // 2):
            subs = []
            for j in range(2):
                for i in range(2):
                    r, g, b, a = sample(src, im.size, (cx * 2 + i - SHIFT_RIGHT) * sx, (ly * 2 + j) * sy, sx, sy)
                    subs.append((r, g, b, a >= CUTOFF))
            row.append(cell(subs))
        out.append(row)
    return out


def main():
    # The site refuses Python's default user agent.
    request = urllib.request.Request(SOURCE, headers={"User-Agent": "hog-build-logo"})
    with urllib.request.urlopen(request, timeout=30) as response:
        light = Image.open(io.BytesIO(response.read())).convert("RGBA")
    art = {"light": cells(light), "dark": cells(cream(light))}
    body = json.dumps(art, ensure_ascii=False, indent=4)
    OUTPUT.write_text(
        "// Written by scripts/build-logo.py from the PostHog logomark. Run it again instead of editing this file.\n"
        "// Each cell is a quadrant block, its foreground color and its background color, or null for the terminal's own.\n\n"
        "export type LogoCell = readonly [glyph: string, foreground: string | null, background: string | null]\n\n"
        f"export const LOGO_ART: Record<'light' | 'dark', readonly (readonly LogoCell[])[]> = {body}\n"
    )
    sys.stdout.write(f"Wrote {OUTPUT}\n")


if __name__ == "__main__":
    main()
