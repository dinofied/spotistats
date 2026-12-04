"""Draws the app logo (green circle, three white arcs) as static/logo.svg and
static/icon.ico. Pure Python, no image libraries. Run once: python make_icon.py
"""
import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).parent / "static"
GREEN = (30, 215, 96)
WHITE = (255, 255, 255)

# (top of arc y, radius, half-width of the span in x, stroke width) in a 0..1 square
ARCS = [
    (0.285, 0.62, 0.285, 0.095),
    (0.455, 0.52, 0.235, 0.080),
    (0.610, 0.44, 0.185, 0.066),
]


def arc_distance(px, py, top, r, half, _w):
    cx, cy = 0.5, top + r
    theta = math.asin(half / r)
    ang = math.atan2(px - cx, cy - py)   # 0 = straight up
    if abs(ang) <= theta:
        return abs(math.hypot(px - cx, py - cy) - r)
    ex = cx + math.copysign(r * math.sin(theta), ang)
    ey = cy - r * math.cos(theta)
    return math.hypot(px - ex, py - ey)


def pixel(x, y, size, ss=4):
    """Supersampled colour + alpha for one pixel."""
    r = g = b = a = 0.0
    for i in range(ss):
        for j in range(ss):
            px = (x + (i + 0.5) / ss) / size
            py = (y + (j + 0.5) / ss) / size
            if math.hypot(px - 0.5, py - 0.5) > 0.5:
                continue
            col = GREEN
            if any(arc_distance(px, py, *arc) <= arc[3] / 2 for arc in ARCS):
                col = WHITE
            r += col[0]; g += col[1]; b += col[2]; a += 1
    n = ss * ss
    if not a:
        return (0, 0, 0, 0)
    return (round(r / a), round(g / a), round(b / a), round(255 * a / n))


def png(size):
    rows = b"".join(
        b"\x00" + bytes(c for x in range(size) for c in pixel(x, y, size)) for y in range(size)
    )
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b"")


def ico(sizes):
    images = [png(s) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = b""
    for s, data in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    return header + entries + b"".join(images)


def svg():
    paths = []
    for top, r, half, w in ARCS:
        theta = math.asin(half / r)
        y = top + r - r * math.cos(theta)
        paths.append(
            f'<path d="M{50 - half * 100:.2f} {y * 100:.2f}A{r * 100:.2f} {r * 100:.2f} 0 0 1 {50 + half * 100:.2f} {y * 100:.2f}" '
            f'stroke-width="{w * 100:.2f}"/>'
        )
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        '<circle cx="50" cy="50" r="50" fill="#1ed760"/>'
        '<g fill="none" stroke="#fff" stroke-linecap="round">' + "".join(paths) + "</g></svg>\n"
    )


if __name__ == "__main__":
    (OUT / "logo.svg").write_text(svg(), encoding="utf-8")
    (OUT / "icon.ico").write_bytes(ico([16, 24, 32, 48, 64, 256]))
    (OUT / "logo.png").write_bytes(png(128))
    print("wrote logo.svg, icon.ico, logo.png")
