"""Генерация иконки приложения (icon.ico) из кода.

Рисует скруглённый синий квадрат с белым символом обновления (две круговые
стрелки) — иконка для RMIS Update Mirror. Запуск: python make_icon.py
Требует Pillow (нужен только для сборки, в exe не входит).
"""
import math
import os

from PIL import Image, ImageDraw

SIZE = 256
SS = 4  # суперсэмплинг для гладких краёв
S = SIZE * SS

BG_TOP = (33, 150, 243)      # #2196f3
BG_BOTTOM = (21, 101, 192)   # #1565c0
WHITE = (255, 255, 255, 255)


def rounded_mask(size: int, radius: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=radius, fill=255)
    return mask


def vertical_gradient(size: int, top, bottom) -> Image.Image:
    grad = Image.new("RGB", (1, size))
    for y in range(size):
        t = y / (size - 1)
        grad.putpixel((0, y), tuple(int(a + (b - a) * t) for a, b in zip(top, bottom)))
    return grad.resize((size, size))


def arrowhead(draw, cx, cy, angle_deg, r, color):
    """Треугольная стрелка на конце дуги, касательно окружности."""
    a = math.radians(angle_deg)
    tip = math.radians(angle_deg + 18)  # смещение «носа» вдоль дуги
    size = r * 0.42
    nose = (cx + r * math.cos(tip), cy + r * math.sin(tip))
    base_out = (cx + (r + size) * math.cos(a), cy + (r + size) * math.sin(a))
    base_in = (cx + (r - size) * math.cos(a), cy + (r - size) * math.sin(a))
    draw.polygon([nose, base_out, base_in], fill=color)


def build() -> Image.Image:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    grad = vertical_gradient(S, BG_TOP, BG_BOTTOM).convert("RGBA")
    img.paste(grad, (0, 0), rounded_mask(S, int(S * 0.22)))

    d = ImageDraw.Draw(img)
    cx = cy = S / 2
    r = S * 0.27
    w = int(S * 0.055)

    # Две дуги, образующие кольцо обновления (с разрывами под стрелки).
    box = [cx - r, cy - r, cx + r, cy + r]
    d.arc(box, start=95, end=250, fill=WHITE, width=w)
    d.arc(box, start=275, end=70, fill=WHITE, width=w)

    # Стрелки на концах дуг.
    arrowhead(d, cx, cy, 250, r, WHITE)
    arrowhead(d, cx, cy, 70, r, WHITE)

    return img.resize((SIZE, SIZE), Image.LANCZOS)


def main():
    icon = build()
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")
    icon.save(out, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    icon.save(os.path.splitext(out)[0] + ".png")  # превью для README/просмотра
    print("Иконка сохранена:", out)


if __name__ == "__main__":
    main()
