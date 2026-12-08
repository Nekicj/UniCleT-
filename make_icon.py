"""Рисует icon.ico для exe: фиолетовый круг с кнопкой «play» на тёмном фоне."""
from pathlib import Path

from PIL import Image, ImageDraw

S = 512
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((16, 16, S - 16, S - 16), radius=112, fill="#1a1c2e")
d.ellipse((96, 96, S - 96, S - 96), fill="#7c83ff")
cx, cy, r = S / 2 + 18, S / 2, 92
d.polygon([(cx - r * 0.75, cy - r), (cx - r * 0.75, cy + r), (cx + r, cy)], fill="#ffffff")

out = Path(__file__).with_name("icon.ico")
img.save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("saved", out)
