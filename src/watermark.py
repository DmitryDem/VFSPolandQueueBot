"""Водяной знак vfsstats.by: диагональная сетка полупрозрачных надписей по всему полю картинки.

Используется карточками сводки (src/cards.py) и всеми графиками matplotlib (stats._save):
сводку и графики копируют в другие чаты без указания источника.
Шрифт — DejaVu Sans Bold из комплекта matplotlib (одинаков локально и на сервере).
"""
from __future__ import annotations

import os

import matplotlib
from PIL import Image, ImageDraw, ImageFont

SITE = "vfsstats.by"
FONT_DIR = os.path.join(matplotlib.get_data_path(), "fonts", "ttf")
BLUE = (42, 120, 214)


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"), size)


def stamp(img: Image.Image, alpha: int = 44, size: int = 56) -> Image.Image:
    """Накладывает сетку надписей SITE под углом; размер шрифта масштабируется от ширины картинки."""
    base = img.convert("RGBA")
    size = max(24, round(size * base.size[0] / 1080))
    f = font(size, bold=True)
    tw = int(f.getlength(SITE)) + 40
    tile = Image.new("RGBA", (tw, size + 40), (0, 0, 0, 0))
    ImageDraw.Draw(tile).text((20, 10), SITE, font=f, fill=(*BLUE, alpha))
    tile = tile.rotate(-24, expand=True, resample=Image.BICUBIC)
    sx, sy = tile.size[0] + 150, tile.size[1] + 50
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    for row, y in enumerate(range(-sy, base.size[1] + sy, sy)):
        off = sx // 2 if row % 2 else 0
        for x in range(-sx, base.size[0] + sx, sx):
            overlay.alpha_composite(tile, (x + off, y))
    return Image.alpha_composite(base, overlay).convert("RGB")


def stamp_file(path: str, alpha: int = 44) -> str:
    """Перезаписывает PNG по пути с водяным знаком; возвращает тот же путь."""
    with Image.open(path) as im:
        out = stamp(im, alpha)
    out.save(path, optimize=True)
    return path
