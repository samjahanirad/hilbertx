"""Draws the Hilbert logo: a Hilbert space-filling curve (order 3) on a dark rounded tile.
python assets/make_logo.py  ->  assets/logo.png (watermark, transparent) + assets/avatar.png (channel/bot photo)"""
import os
from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))


def d2xy(n, d):
    x = y = 0
    s, t = 1, d
    while s < n:
        rx = 1 & (t // 2)
        ry = 1 & (t ^ rx)
        if ry == 0:
            if rx == 1:
                x, y = s - 1 - x, s - 1 - y
            x, y = y, x
        x += s * rx
        y += s * ry
        t //= 4
        s *= 2
    return x, y


def draw(size, bg, order=3, pad=0.2, width=0.055):
    S = size * 4
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    if bg:
        dr.rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * 0.22), fill=(14, 14, 22, 235))
    n = 2 ** order
    cell = S * (1 - 2 * pad) / (n - 1)
    pts = [(S * pad + x * cell, S * pad + (n - 1 - y) * cell) for x, y in (d2xy(n, i) for i in range(n * n))]
    w = int(S * width)
    # gradient cyan -> magenta along the curve
    for i in range(len(pts) - 1):
        t = i / (len(pts) - 2)
        col = (int(37 + t * (255 - 37)), int(244 - t * (244 - 45)), int(238 - t * (238 - 85)), 255)
        dr.line([pts[i], pts[i + 1]], fill=col, width=w)
        dr.ellipse([pts[i][0] - w / 2, pts[i][1] - w / 2, pts[i][0] + w / 2, pts[i][1] + w / 2], fill=col)
    dr.ellipse([pts[-1][0] - w / 2, pts[-1][1] - w / 2, pts[-1][0] + w / 2, pts[-1][1] + w / 2], fill=col)
    return im.resize((size, size), Image.LANCZOS)


draw(512, bg=True).save(os.path.join(HERE, "logo.png"))
draw(640, bg=True, pad=0.24).convert("RGB").save(os.path.join(HERE, "avatar.png"))
print("logo.png + avatar.png written")
