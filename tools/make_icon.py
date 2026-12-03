"""Zeichnet das Strom-App-Icon: Verlauf, Ladering, leuchtender Blitz."""
import math
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

S = 2048  # Arbeitsgrösse, wird am Schluss verkleinert


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(len(a)))


def diagonal_gradient(size, c1, c2):
    small = Image.new("RGB", (256, 256))
    px = small.load()
    for y in range(256):
        for x in range(256):
            px[x, y] = lerp(c1, c2, (x + y) / 510)
    return small.resize((size, size), Image.BICUBIC)


def vertical_gradient(size, c1, c2):
    g = Image.new("RGB", (1, 256))
    for y in range(256):
        g.putpixel((0, y), lerp(c1, c2, y / 255))
    return g.resize((size, size), Image.BICUBIC)


# Hintergrund: Nachtblau → Petrol
img = diagonal_gradient(S, (12, 23, 42), (10, 110, 92)).convert("RGBA")

# Weiches Licht von oben links
light = Image.new("L", (S, S), 0)
ImageDraw.Draw(light).ellipse((-S * 0.3, -S * 0.45, S * 0.9, S * 0.55), fill=70)
light = light.filter(ImageFilter.GaussianBlur(S * 0.12))
img = Image.composite(Image.new("RGBA", (S, S), (120, 255, 210, 255)), img, light)

cx = cy = S / 2
r = S * 0.335
w = S * 0.058

# Ladering: Grundring dezent, Ladestand-Bogen leuchtend
ring = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(ring)
box = (cx - r, cy - r, cx + r, cy + r)
d.ellipse(box, outline=(255, 255, 255, 38), width=int(w))

arc_layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
da = ImageDraw.Draw(arc_layer)
start, end = -90, 180  # 75 % geladen, im Uhrzeigersinn ab oben
da.arc(box, start, end, fill=(74, 222, 128, 255), width=int(w))
for ang in (start, end):  # runde Enden
    a = math.radians(ang)
    ex, ey = cx + (r - w / 2) * math.cos(a), cy + (r - w / 2) * math.sin(a)
    da.ellipse((ex - w / 2, ey - w / 2, ex + w / 2, ey + w / 2), fill=(74, 222, 128, 255))
# Ring-Verlauf: von Grün (oben) zu Gelbgrün (Ende)
arc_tint = diagonal_gradient(S, (52, 211, 153), (190, 242, 100)).convert("RGBA")
arc_tint.putalpha(arc_layer.getchannel("A"))
arc_glow = arc_tint.filter(ImageFilter.GaussianBlur(S * 0.02))
img = Image.alpha_composite(img, ring)
img = Image.alpha_composite(img, arc_glow)
img = Image.alpha_composite(img, arc_tint)

# Blitz
bolt = [(0.585, 0.205), (0.345, 0.545), (0.482, 0.545), (0.425, 0.800),
        (0.672, 0.448), (0.532, 0.448), (0.618, 0.205)]
scale = 0.92
pts = [((x - 0.5) * scale * S + cx, (y - 0.5) * scale * S + cy) for x, y in bolt]
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).polygon(pts, fill=255)
mask = mask.filter(ImageFilter.GaussianBlur(1.2))

glow = Image.new("RGBA", (S, S), (255, 196, 40, 0))
glow.putalpha(mask.filter(ImageFilter.GaussianBlur(S * 0.045)).point(lambda v: int(v * 0.85)))
img = Image.alpha_composite(img, glow)

shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
shadow.putalpha(ImageChops.offset(mask, 0, int(S * 0.012)).filter(ImageFilter.GaussianBlur(S * 0.01)).point(lambda v: int(v * 0.35)))
img = Image.alpha_composite(img, shadow)

fill = vertical_gradient(S, (255, 236, 120), (255, 160, 20)).convert("RGBA")
fill.putalpha(mask)
img = Image.alpha_composite(img, fill)

# Glanzkante oben am Blitz
shine = Image.new("L", (S, S), 0)
ImageDraw.Draw(shine).polygon(pts, fill=255)
cut = Image.new("L", (S, S), 0)
ImageDraw.Draw(cut).rectangle((0, 0, S, cy - S * 0.04), fill=255)
shine = ImageChops.multiply(shine, cut).filter(ImageFilter.GaussianBlur(S * 0.004)).point(lambda v: int(v * 0.28))
img = Image.alpha_composite(img, Image.merge("RGBA", (*[Image.new("L", (S, S), 255)] * 3, shine)))

out = Path(sys.argv[1])
final = img.convert("RGB")
for n in (1024, 512, 192, 180):
    final.resize((n, n), Image.LANCZOS).save(out / f"icon-{n}.png", optimize=True)
print("ok")
