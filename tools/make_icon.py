"""Иконка wf-recorder: водопад спектра + точка записи -> wf_recorder.ico/.png."""
import math, os, random
from PIL import Image, ImageDraw
S, OUT = 1024, os.path.join(os.path.dirname(__file__), "..", "wf_recorder")
PAL = [(0, 0, 4), (40, 11, 84), (101, 21, 110), (159, 42, 99), (212, 72, 66), (245, 125, 21), (250, 193, 39), (252, 255, 164)]
col = lambda v: tuple(int(a + (b - a) * (v * 7 % 1)) for a, b in zip(PAL[min(int(v * 7), 6)], PAL[min(int(v * 7), 6) + 1]))
spec = lambda x, t: 0.18 + 0.75 * math.exp(-((x - 0.33 - 0.02 * math.sin(t * 6)) / 0.05) ** 2) + 0.5 * math.exp(-((x - 0.7) / 0.035) ** 2)
img = Image.new("RGBA", (S, S)); d = ImageDraw.Draw(img); random.seed(7)
mask = Image.new("L", (S, S)); ImageDraw.Draw(mask).rounded_rectangle((40, 40, S - 40, S - 40), 210, fill=255)
wf = Image.new("RGB", (S, S), (14, 17, 34)); w = ImageDraw.Draw(wf); x0, x1, y0, y1 = 130, S - 130, 400, S - 130
for r in range(40):
    for c in range(64):
        v = max(0.0, min(0.999, spec(c / 63, r / 39) * (1 - 0.45 * r / 39) + random.uniform(-0.06, 0.06)))
        w.rectangle((x0 + c * (x1 - x0) / 64, y0 + r * (y1 - y0) / 40, x0 + (c + 1) * (x1 - x0) / 64, y0 + (r + 1) * (y1 - y0) / 40), fill=col(v))
pts = [(x0 + i / 200 * (x1 - x0), 350 - 220 * min(1, spec(i / 200, 0))) for i in range(201)]
w.line(pts, fill=(236, 242, 255), width=22, joint="curve")
img.paste(wf, (0, 0), mask)
d.ellipse((S - 330, 90, S - 110, 310), fill=(255, 255, 255)); d.ellipse((S - 305, 115, S - 135, 285), fill=(229, 57, 53))
img.save(OUT + ".png"); img.resize((256, 256), Image.LANCZOS).save(OUT + ".ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
