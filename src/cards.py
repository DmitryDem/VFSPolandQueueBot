"""Карточки-картинки ежедневной сводки по округам (Pillow).

Одна карточка на округ (города одной волны раздач, см. stats.WAVE_GROUPS): город → типы виз →
«очередь дошла до», медиана ожидания письма, «записи в ВЦ до». По всему полю — диагональный
водяной знак vfsstats.by, снизу — плашка с сайтом и ботом: сводку копируют в другие чаты без
указания источника, картинку с водяным знаком так просто не перепечатать.
Упоминания источника стоят и внутри контента (надзаголовок, плашка раздачи, подпись у каждого
города, строка «Источник» под таблицей): картинки распознают ИИ в текст и постят как свой —
пусть источник уезжает вместе с цифрами, а вырезать его приходится построчно.

Водяной знак и шрифт (DejaVu Sans из комплекта matplotlib) — в src/watermark.py.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from tempfile import NamedTemporaryFile

from PIL import Image, ImageDraw, ImageFont

from src import db, stats, watermark
from src.watermark import SITE

GROUP_TAG = "@vfspolandstats"  # публичный адрес группы (main.GROUP_URL)

_font = watermark.font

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


def _fmt(d: date | None) -> str:
    return d.strftime("%d.%m") if d else "—"


def _next_wave(interval: int, anchor: date, today: date) -> date:
    delta = (today - anchor).days
    if delta >= 0 and delta % interval == 0:
        return today
    if delta < 0:
        return anchor
    return anchor + timedelta(days=((delta // interval) + 1) * interval)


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
    height = top + sum(96 + ROW_H * len(rs) + 32 for _, rs in blocks) + 84 + FOOTER_H
    img = Image.new("RGB", (W, height), BG)
    d = ImageDraw.Draw(img)

    d.text((PAD, 44), f"ОЧЕРЕДЬ VFS · ВИЗА В ПОЛЬШУ · {SITE.upper()}", font=_font(22), fill=INK3)
    d.text((PAD, 80), title, font=_font(60, bold=True), fill=INK)
    f = _font(28, bold=True)
    ds = today.strftime("%d.%m.%Y")
    d.text((W - PAD - f.getlength(ds), 50), ds, font=f, fill=INK2)
    if next_wave:
        label = ("раздача приглашений сегодня" if next_wave == today
                 else f"ближайшая раздача: {_WD[next_wave.weekday()]} {next_wave.strftime('%d.%m')}")
        _pill(d, PAD, 168, f"{label} · расписание на {SITE}", _font(24, bold=True))

    hf = _font(19)
    for x, t in zip(COLS, ("ТИП ВИЗЫ", "ОЧЕРЕДЬ ДОШЛА ДО", "ОЖИДАНИЕ", "ЗАПИСИ ДО")):
        d.text((x, 244), t, font=hf, fill=INK3)

    y = top - 12
    for city, rs in blocks:
        d.rounded_rectangle((PAD - 16, y, W - PAD + 16, y + 96 + ROW_H * len(rs) + 8),
                            radius=18, fill=CARD, outline=LINE, width=2)
        d.text((PAD + 8, y + 22), _CITY_TITLE.get(city, city), font=_font(40, bold=True), fill=INK)
        src, sf = f"данные участников {GROUP_TAG}", _font(20)
        d.text((W - PAD - 8 - sf.getlength(src), y + 38), src, font=sf, fill=INK3)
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
    d.text((PAD, y + 58), f"Источник: анкеты участников группы {GROUP_TAG} · полная статистика — {SITE}",
           font=_font(19, bold=True), fill=INK2)
    img = watermark.stamp(img)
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

# ---------- отчёт о прошедшей раздаче (картинка по округу) ----------

WAVE_MIN_LETTERS = 3   # меньше писем за день — раздачи «не было», молчим


@dataclass
class WaveRow:
    visa: str
    letters: int
    before: datetime | None   # фронт до раздачи
    after: datetime | None    # фронт после
    wait_med: int | None      # медиана ожидания у получивших в этот день


def wave_rows(city: str, visa_types: dict[str, str], wave: date, rows) -> list[WaveRow]:
    """Строки отчёта по городу: письма с датой wave, фронт до/после, медиана ожидания."""
    by: dict[str, list[tuple[datetime, date, date]]] = {}
    for r in rows:
        if r["city"] != city or r["suspect"] or not r["letter_date"]:
            continue
        q, l = stats._try_d(r["queue_date"]), stats._try_d(r["letter_date"])
        if not q or not l or l < q:
            continue
        by.setdefault(r["visa_type"], []).append((stats._queue_dt(q, r["queue_time"]), l, q))
    out = []
    for visa in VISA_ORDER:
        lst = by.get(visa)
        if not lst or visa not in visa_types:
            continue
        today_l = [x for x in lst if x[1] == wave]
        before = max((q for q, l, _ in lst if l < wave), default=None)
        after = max((q for q, l, _ in lst if l <= wave), default=None)
        if not today_l and before == after:
            continue
        waits = sorted((l - q0).days for _, l, q0 in today_l)
        med = waits[len(waits) // 2] if waits else None
        out.append(WaveRow(visa, len(today_l), before, after, med))
    return out


def _adv_text(before: datetime | None, after: datetime | None) -> str:
    if not before or not after or after <= before:
        return "фронт не сдвинулся"
    d = (after - before).total_seconds() / 86400
    if d >= 1:
        return f"+{d:.0f} дн. очереди"
    if d * 24 >= 1:
        return f"+{d * 24:.0f} ч очереди"
    return f"+{d * 1440:.0f} мин очереди"


def _fdt(x: datetime | None) -> str:
    if not x:
        return "—"
    return x.strftime("%d.%m %H:%M") if (x.hour or x.minute) else x.strftime("%d.%m")


def render_wave_card(title: str, cities: list[str], visa_types: dict[str, str], wave: date,
                     rows) -> tuple[str | None, int]:
    """PNG отчёта о раздаче по округу и число писем за день; (None, n), если писем < WAVE_MIN_LETTERS."""
    blocks = [(c, wave_rows(c, visa_types, wave, rows)) for c in cities]
    blocks = [(c, rs) for c, rs in blocks if rs]
    total = sum(r.letters for _, rs in blocks for r in rs)
    if total < WAVE_MIN_LETTERS:
        return None, total
    ROW = 92
    top = 290
    height = top + sum(96 + ROW * len(rs) + 32 for _, rs in blocks) + 84 + FOOTER_H
    img = Image.new("RGB", (W, height), BG)
    d = ImageDraw.Draw(img)
    d.text((PAD, 44), f"РАЗДАЧА ПРИГЛАШЕНИЙ · {SITE.upper()}", font=_font(22), fill=INK3)
    d.text((PAD, 80), f"{wave:%d.%m} ({_WD[wave.weekday()]}) · {title}", font=_font(52, bold=True), fill=INK)
    _pill(d, PAD, 160, f"за день по анкетам участников: {total} писем", _font(24, bold=True))
    hf = _font(19)
    cols = (PAD, 350, 445, 930)
    for x, t in zip(cols, ("ТИП ВИЗЫ", "ПИСЕМ", "ФРОНТ: БЫЛО → СТАЛО", "ЖДАЛИ")):
        d.text((x, 236), t, font=hf, fill=INK3)
    y = top - 12
    for city, rs in blocks:
        d.rounded_rectangle((PAD - 16, y, W - PAD + 16, y + 96 + ROW * len(rs) + 8), radius=18, fill=CARD,
                            outline=LINE, width=2)
        d.text((PAD + 8, y + 22), _CITY_TITLE.get(city, city), font=_font(40, bold=True), fill=INK)
        src, sf = f"данные участников {GROUP_TAG}", _font(20)
        d.text((W - PAD - 8 - sf.getlength(src), y + 38), src, font=sf, fill=INK3)
        y += 84
        for r in rs:
            d.line((PAD + 8, y, W - PAD - 8, y), fill=LINE, width=1)
            d.text((cols[0] + 8, y + 26), VISA_SHORT.get(r.visa, visa_types[r.visa]), font=_font(27, bold=True), fill=INK)
            d.text((cols[1] + 8, y + 24), str(r.letters), font=_font(32, bold=True), fill=INK if r.letters else INK3)
            d.text((cols[2], y + 16), f"{_fdt(r.before)} → {_fdt(r.after)}", font=_font(26, bold=True), fill=BLUE)
            d.text((cols[2], y + 56), _adv_text(r.before, r.after), font=_font(20),
                   fill=GREEN if r.after and r.before and r.after > r.before else INK3)
            d.text((cols[3], y + 24), f"{r.wait_med} дн." if r.wait_med is not None else "—", font=_font(26, bold=True), fill=INK)
            y += ROW
        y += 12 + 32
    d.text((PAD, y + 4), "Фронт — до какой даты постановки дошли приглашения · ждали — медиана дней до письма",
           font=_font(19), fill=INK2)
    d.text((PAD, y + 30), "у получивших в этот день · цифры уточнятся, когда участники дополнят анкеты",
           font=_font(19), fill=INK2)
    d.text((PAD, y + 58), f"Источник: анкеты участников группы {GROUP_TAG} · полная статистика — {SITE}",
           font=_font(19, bold=True), fill=INK2)
    img = watermark.stamp(img)
    _footer(ImageDraw.Draw(img), height - FOOTER_H, wave)
    tmp = NamedTemporaryFile(suffix=".png", delete=False)
    img.save(tmp.name, optimize=True)
    tmp.close()
    return tmp.name, total


def render_wave_cards(cities: list[str], visa_types: dict[str, str], today: date | None = None
                      ) -> list[tuple[str, str, int]]:
    """Отчёты по округам, у которых сегодня по расписанию была раздача: [(путь, заголовок округа, писем)].
    Округа без раздачи сегодня и с < WAVE_MIN_LETTERS писем пропускаются (молчим)."""
    today = today or date.today()
    rows = db.reports_for_survival_times()
    out = []
    for _label, group, _wd, interval, anchor in stats.WAVE_GROUPS:
        group = [c for c in group if c in cities]
        if not group or stats.next_wave_date(group[0], today) != today:
            continue
        title = _DISTRICT_TITLE.get(group[0], ", ".join(group))
        path, n = render_wave_card(title, group, visa_types, today, rows)
        if path:
            out.append((path, title, n))
    return out

