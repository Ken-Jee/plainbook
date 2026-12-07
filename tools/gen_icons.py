#!/usr/bin/env python3
import pathlib
import struct
import zlib

INK = (17, 17, 17)
TILE = (30, 30, 30)
LIME = (197, 240, 90)


def _png(w, h, px):
    def chunk(typ, data):
        c = typ + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw += bytes(px[y * w + x])
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def _rounded(px, size, x0, y0, x1, y1, r, color):
    for y in range(y0, y1):
        for x in range(x0, x1):
            dx = max(x0 + r - x, 0, x - (x1 - 1 - r))
            dy = max(y0 + r - y, 0, y - (y1 - 1 - r))
            if dx * dx + dy * dy <= r * r:
                px[y * size + x] = color


def gen(size, padding=0.0):
    px = [INK] * (size * size)
    m = int(size * (0.20 + padding))
    inner = size - 2 * m
    _rounded(px, size, m, m, size - m, size - m, int(inner * 0.06), TILE)
    pad = int(inner * 0.18)
    bar_w = int((inner - 2 * pad) * 0.22)
    gap = ((inner - 2 * pad) - 3 * bar_w) // 2
    for i, hr in enumerate([0.38, 0.6, 0.86]):
        bx = m + pad + i * (bar_w + gap)
        bh = int((inner - 2 * pad) * hr)
        by = size - m - pad - bh
        _rounded(px, size, bx, by, bx + bar_w, size - m - pad, max(1, bar_w // 10), LIME)
    return _png(size, size, px)


if __name__ == "__main__":
    out = pathlib.Path(__file__).resolve().parent
    for s in (192, 512):
        (out / f"icon-{s}.png").write_bytes(gen(s))
    (out / "apple-touch-icon.png").write_bytes(gen(180, padding=-0.06))
    print("wrote icon-192.png icon-512.png apple-touch-icon.png")
