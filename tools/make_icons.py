# Renders the app icon as PNG (pure Python): gradient, glass disc, play triangle.
# Usage: python tools/make_icons.py static
import math, struct, sys, zlib
def png(path, size, ss=3):
    N = size * ss
    def px(x, y):
        u, v = x / N, y / N
        # background: diagonal gradient indigo -> violet -> pink
        t = (u + v) / 2
        stops = [(0, (49, 46, 129)), (.55, (124, 58, 237)), (1, (236, 72, 153))]
        for (a, ca), (b, cb) in zip(stops, stops[1:]):
            if t <= b:
                k = (t - a) / (b - a); c = [ca[i] + (cb[i] - ca[i]) * k for i in range(3)]; break
        cx, cy = u - .5, v - .5
        r = math.hypot(cx, cy)
        # glass disc
        if r < .34:
            hl = .22 + .18 * max(0, -cy / .34)       # brighter at the top
            c = [ci + (255 - ci) * hl for ci in c]
        if .34 <= r < .352:
            c = [ci + (255 - ci) * .55 for ci in c]   # rim
        # play triangle
        tx, ty = cx + .035, cy
        if tx > -.09 and abs(ty) < (.15 - (tx + .09)) * .6 and tx < .16:
            c = [255, 255, 255]
        return c
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            acc = [0, 0, 0]
            for sy in range(ss):
                for sx in range(ss):
                    c = px(x * ss + sx + .5, y * ss + sy + .5)
                    for i in range(3): acc[i] += c[i]
            row += bytes(int(a / ss / ss) for a in acc)
        rows.append(bytes(row))
    raw = b"".join(rows)
    def chunk(t, d): return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    open(path, "wb").write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
                           + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
out = sys.argv[1]
png(out + "/icon-180.png", 180)
png(out + "/icon-512.png", 512, 2)
