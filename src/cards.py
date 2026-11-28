"""Карточки-картинки ежедневной сводки по округам (Pillow).

Одна карточка на округ (города одной волны раздач, см. stats.WAVE_GROUPS): город → типы виз →
«очередь дошла до», медиана ожидания письма, «записи в ВЦ до». По всему полю — диагональный
водяной знак vfsstats.by, снизу — плашка с сайтом и ботом: сводку копируют в другие чаты без
указания источника, картинку с водяным знаком так просто не перепечатать.

Шрифт — DejaVu Sans из комплекта matplotlib: одинаков локально и на сервере, без системных зависимостей.
"""
from __future__ import annotations

import os
from datetime import date, timedelta
from tempfile import NamedTemporaryFile

import matplotlib
from PIL import Image, ImageDraw, ImageFont

from src import stats

SITE = "vfsstats.by"
_FONT_DIR = os.path.join(matplotlib.get_data_path(), "fonts", "ttf")

# палитра — как у графиков (светлая тема)
BG = (252, 252, 251)
CARD = (255, 255, 255)
INK = (11, 11, 11)
INK2 = (82, 81, 78)
INK3 = (140, 139, 135)
BLUE = (42, 120, 214)
GREEN = (0, 131, 0)
GREEN_SOFT = (230, 245, 230)
LINE = (230, 229, 225)
FOOTER_BG = (17, 24, 39)
FOOTER_INK = (176, 184, 196)

VISA_SHORT = {
    "D_WORK": "D · работа",
    "D_DRIVER": "D · водители",
    "D_OTHER": "D · иные цели",
    "D_STUDENT": "D · учёба",
    "D_KARTA": "D · Карта поляка",
    "C_OTHER": "Шенген C",
}
VISA_ORDER = ["D_WORK", "D_DRIVER", "D_OTHER", "D_STUDENT", "D_KARTA", "C_OTHER"]
_DISTRICT_TITLE = {"Минск": "Минский округ", "Брест": "Брестский округ", "Гродно": "Гродненский округ"}
_CITY_TITLE = {"Могилев": "Могилёв"}
_WD = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

W = 1080
PAD = 56
ROW_H = 66
FOOTER_H = 112
COLS = (PAD, 420, 730, 910)


def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(os.path.join(_FONT_DIR, "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"), size)


def _fmt(d: date | None) -> str:
    return d.strftime("%d.%m") if d else "—"


def _next_wave(interval: int, anchor: date, today: date) -> date:
    delta = (today - anchor).days
    if delta >= 0 and delta % interval == 0:
        return today
    if delta < 0:
        return anchor
    return anchor + timedelta(days=((delta // interval) + 1) * interval)


def _watermark(img: Image.Image, alpha: int = 44) -> Image.Image:
    """Диагональная сетка полупрозрачных надписей SITE по всему полю."""
    base = img.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    f = _font(56, bold=True)
    tw = int(f.getlength(SITE)) + 40
    tile = Image.new("RGBA", (tw, 96), (0, 0, 0, 0))
    ImageDraw.Draw(tile).text((20, 10), SITE, font=f, fill=(*BLUE, alpha))
    tile = tile.rotate(-24, expand=True, resample=Image.BICUBIC)
    sx, sy = tile.size[0] + 150, tile.size[1] + 50
    for row, y in enumerate(range(-sy, base.size[1] + sy, sy)):
        off = sx // 2 if row % 2 else 0
        for x in range(-sx, base.size[0] + sx, sx):
            overlay.alpha_composite(tile, (x + off, y))
    return Image.alpha_composite(base, overlay).convert("RGB")


def _footer(d: ImageDraw.ImageDraw, y: int, today: date) -> None:
    d.rectangle((0, y, W, y + FOOTER_H), fill=FOOTER_BG)
    d.text((PAD, y + 22), SITE, font=_font(38, bold=True), fill=(255, 255, 255))
    d.text((PAD, y + 72), f"Статистика очереди VFS в Польшу · собрана участниками · срез {today.strftime('%d.%m.%Y')}",
           font=_font(20), fill=FOOTER_INK)
    f = _font(26, bold=True)
    d.text((W - PAD - f.getlength(stats.BOT_TAG), y + 26), stats.BOT_TAG, font=f, fill=(255, 255, 255))


def _pill(d: ImageDraw.ImageDraw, x: int, y: int, text: str, f: ImageFont.FreeTypeFont) -> None:
    tw = int(f.getlength(text))
    h = f.size + 18
    d.rounded_rectangle((x, y, x + tw + 36, y + h), radius=h // 2, fill=GREEN_SOFT)
    d.text((x + 18, y + 7), text, font=f, fill=GREEN)


def _city_rows(city: str, visa_types: dict[str, str]) -> list[tuple[str, stats.Stats]]:
    rows = []
    for visa in visa_types:
        s = stats.collect_cached(city, visa)
        if s.total and s.front_queue_date:
            rows.append((visa, s))
    rows.sort(key=lambda r: VISA_ORDER.index(r[0]) if r[0] in VISA_ORDER else 99)
    return rows


def render_district_card(title: str, cities: list[str], visa_types: dict[str, str],
                         next_wave: date | None, today: date) -> str | None:
    """PNG карточки округа; None, если ни в одном городе нет данных."""
    blocks = [(c, _city_rows(c, visa_types)) for c in cities]
    blocks = [(c, rs) for c, rs in blocks if rs]
    if not blocks:
        return None
    top = 300
    height = top + sum(96 + ROW_H * len(rs) + 32 for _, rs in blocks) + 56 + FOOTER_H
    img = Image.new("RGB", (W, height), BG)
    d = ImageDraw.Draw(img)

    d.text((PAD, 44), "ОЧЕРЕДЬ VFS · ВИЗА В ПОЛЬШУ", font=_font(22), fill=INK3)
    d.text((PAD, 80), title, font=_font(60, bold=True), fill=INK)
    f = _font(28, bold=True)
    ds = today.strftime("%d.%m.%Y")
    d.text((W - PAD - f.getlength(ds), 50), ds, font=f, fill=INK2)
    if next_wave:
        label = ("раздача приглашений сегодня" if next_wave == today
                 else f"ближайшая раздача: {_WD[next_wave.weekday()]} {next_wave.strftime('%d.%m')}")
        _pill(d, PAD, 168, label, _font(24, bold=True))

    hf = _font(19)
    for x, t in zip(COLS, ("ТИП ВИЗЫ", "ОЧЕРЕДЬ ДОШЛА ДО", "ОЖИДАНИЕ", "ЗАПИСИ ДО")):
        d.text((x, 244), t, font=hf, fill=INK3)

    y = top - 12
    for city, rs in blocks:
        d.rounded_rectangle((PAD - 16, y, W - PAD + 16, y + 96 + ROW_H * len(rs) + 8),
                            radius=18, fill=CARD, outline=LINE, width=2)
        d.text((PAD + 8, y + 22), _CITY_TITLE.get(city, city), font=_font(40, bold=True), fill=INK)
        y += 84
        for visa, s in rs:
            d.line((PAD + 8, y, W - PAD - 8, y), fill=LINE, width=1)
            d.text((COLS[0] + 8, y + 18), VISA_SHORT.get(visa, visa_types[visa]), font=_font(27, bold=True), fill=INK)
            front = _fmt(s.front_queue_date) + (f"  {s.front_queue_time}" if s.front_queue_time else "")
            d.text((COLS[1], y + 14), front, font=_font(34, bold=True), fill=BLUE)
            med = f"{s.median_wait} дн." if s.median_wait is not None else "—"
            d.text((COLS[2], y + 18), med, font=_font(27, bold=True), fill=INK)
            d.text((COLS[3], y + 18), _fmt(s.slots_until), font=_font(27, bold=True), fill=INK)
            y += ROW_H
        y += 12 + 32
    d.text((PAD, y + 4), "Очередь дошла до — дата постановки последних получивших письмо ·",
           font=_font(19), fill=INK2)
    d.text((PAD, y + 30), "ожидание — медиана дней от постановки до письма · записи до — последние слоты в ВЦ",
           font=_font(19), fill=INK2)
    img = _watermark(img)
    _footer(ImageDraw.Draw(img), height - FOOTER_H, today)
    tmp = NamedTemporaryFile(suffix=".png", delete=False)
    img.save(tmp.name, optimize=True)
    tmp.close()
    return tmp.name


def render_district_cards(cities: list[str], visa_types: dict[str, str],
                          today: date | None = None) -> list[str]:
    """Карточки по округам из stats.WAVE_GROUPS (+ «Другие города» для городов вне расписания)."""
    today = today or date.today()
    paths: list[str] = []
    covered: set[str] = set()
    for _label, group, _wd, interval, anchor in stats.WAVE_GROUPS:
        group = [c for c in group if c in cities]
        if not group:
            continue
        covered.update(group)
        title = _DISTRICT_TITLE.get(group[0], ", ".join(group))
        p = render_district_card(title, group, visa_types, _next_wave(interval, anchor, today), today)
        if p:
            paths.append(p)
    rest = [c for c in cities if c not in covered]
    if rest:
        p = render_district_card("Другие города", rest, visa_types, None, today)
        if p:
            paths.append(p)
    return paths
