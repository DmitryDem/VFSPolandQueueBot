"""Статистика и прогноз очереди по анкетам пользователей.

Терминология:
- «завершённая» анкета — есть и дата постановки в очередь, и дата письма-приглашения;
- «ожидающая» — письмо ещё не пришло;
- скорость очереди — приглашений в день за последние N дней;
- горизонт записи — через сколько дней после письма дают ближайший слот в ВЦ;
- фронт очереди — доля получивших письмо в разрезе месяца постановки;
- выбросы — даты, по которым анкет аномально мало на фоне остальных
  (вероятно, дата указана ошибочно), из сводки исключаются.

Результаты кешируются на CACHE_TTL секунд; новая/изменённая анкета сбрасывает
кеш своей пары (город, тип визы) — см. note_write.
"""
from __future__ import annotations

import json
import time
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import median
from tempfile import NamedTemporaryFile

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

from src import db, watermark

VELOCITY_WINDOW_DAYS = 14   # окно для скорости очереди
WAIT_WINDOW_DAYS = 60       # окно «свежих» приглашений для медианного ожидания
LAST_DATES_SHOWN = 7        # сколько последних дат письма показывать
MIN_DATES_FOR_OUTLIERS = 4  # с какого числа разных дат включать отсев выбросов
OUTLIER_WINDOW_DAYS = 30    # выбросы ищем среди свежих дат
HORIZON_WINDOW_DAYS = 30    # окно «текущего» горизонта записи
MONTHS_SHOWN = 6            # сколько месяцев постановки показывать
CACHE_TTL = 3600            # кеш статистики, секунд
CACHE_MAX_WRITES = 1        # сколько новых анкет кеш может «пережить» до сброса
                            # (1 = сброс на каждую запись; кеш ускоряет только чтение)
SPIKE_MIN_COUNT = 3         # минимум приглашений за дату для алерта
SPIKE_VELOCITY_FACTOR = 2   # во сколько раз выше средней скорости
SUSPECT_MIN_DAYS = 7        # абсолютный пол правдоподобного ожидания письма
SUSPECT_MEDIAN_FRACTION = 0.25  # подозрительно, если ожидание < 25% медианы
JUMP_MIN_AHEAD = 5          # письмо при >= N ждущих, вставших раньше (и ещё в чате) — «мимо очереди»
VISA_TERM_MIN = 3           # минимум анкет со сроком визы, чтобы показывать «на какой срок дают»
# корзины срока выданной визы: (верхняя граница в днях, подпись)
VISA_TERM_BUCKETS = [(29, "под поездку"), (45, "1 месяц"), (135, "3 месяца"),
                     (270, "полгода"), (450, "1 год"), (900, "2 года")]
WAIT_CHART_MIN_EVENTS = 6   # минимум писем, чтобы город попал на график ожидания (город×тип)
SLOT_MAX_HORIZON_DAYS = 21  # БУДУЩИЕ даты записи дальше этого от письма считаем ошибкой ввода
SLOT_HOLIDAY_HORIZON_DAYS = 45  # …но для писем в новогодний период (ВЦ раздаёт слоты через каникулы:
SLOT_HOLIDAY_FROM = (12, 1)     # в декабре 2026 — на 23–47 дн. вперёд). Окно по дате письма:
SLOT_HOLIDAY_TO = (1, 15)       # (месяц, день) включительно, с переходом через Новый год
SLOT_MIN_ANKETS = 2         # минимум анкет со слотами в волне, чтобы верить «записи до …»
KM_FORECAST_MIN_EVENTS = 8  # минимум писем для KM-оценки в персональном прогнозе (город×тип)

BOT_TAG = "@Visa_Poland_Info_Bot"
BOT_URL = "https://t.me/" + BOT_TAG.lstrip("@")
# payload deep-link'ов `?start=...` для команд: в постах группы вместо «/my» ставим ссылку,
# иначе нажатие на /my отправляет команду в чат, а бот в группе на команды не отвечает
DEEP_LINKS = {"my": "menu_my", "stats": "menu_stats", "notify": "notify", "queue": "menu_queue",
              "mine": "menu_mine", "docs": "docs", "report": "go", "near": "menu_mine", "start": "go"}


def deep_link(cmd: str, text: str) -> str:
    """HTML-ссылка на команду бота в личке: deep_link("my", "мой прогноз")."""
    return f'<a href="{BOT_URL}?start={DEEP_LINKS[cmd]}">{text}</a>'

# палитра графиков (валидированная, светлая тема)
SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK2 = "#52514e"
BLUE = "#2a78d6"
GREEN = "#008300"
NEUTRAL = "#d8d7d3"
GRID = "#e6e5e1"


def slot_max_horizon(letter_date: date) -> int:
    """Допустимый горизонт записи после письма: обычный или праздничный (письмо в окне НГ)."""
    md = (letter_date.month, letter_date.day)
    if md >= SLOT_HOLIDAY_FROM or md <= SLOT_HOLIDAY_TO:
        return SLOT_HOLIDAY_HORIZON_DAYS
    return SLOT_MAX_HORIZON_DAYS


def _d(iso: str) -> date:
    return datetime.strptime(iso, "%Y-%m-%d").date()


def _fmt(d: date) -> str:
    return d.strftime("%d.%m.%Y")


@dataclass
class Stats:
    city: str
    visa_type: str
    total: int = 0
    completed: list[tuple[date, date]] = field(default_factory=list)  # (в очередь, письмо)
    pending: list[date] = field(default_factory=list)                 # в очередь, ждут письмо
    counts: dict[date, int] = field(default_factory=dict)             # приглашений на дату письма
    outliers: dict[date, int] = field(default_factory=dict)           # отброшенные даты
    median_wait: int | None = None       # медианное ожидание письма, дней
    velocity: float | None = None        # приглашений/день, последние 14 дн.
    velocity_prev: float | None = None   # приглашений/день, предыдущие 14 дн.
    forecast_wait: int | None = None     # прогноз ожидания для вставших сегодня
    horizon_median: int | None = None    # горизонт записи, дней (последние 30 дн.)
    horizon_prev: int | None = None      # горизонт записи в предыдущие 30 дн.
    months: list[tuple[str, int, int]] = field(default_factory=list)  # (MM.YYYY, с письмом, всего)
    queue_months: list[tuple[str, int]] = field(default_factory=list)  # (MM.YYYY, постановок)
    queue_days: dict[date, int] = field(default_factory=dict)          # постановки по дням акт. месяца
    queue_day_outliers: dict[date, int] = field(default_factory=dict)
    active_month: str | None = None
    weekly_medians: list[tuple[str, int]] = field(default_factory=list)  # (дата нач. недели, медиана)
    passport_median: int | None = None   # подача -> паспорт, дней (медиана)
    approved: int = 0                    # виз получено
    refused: int = 0                     # отказов
    invites_today: int = 0               # приглашений с сегодняшней датой письма
    recent_7d: int = 0                   # анкет за последние 7 дней
    suspect_count: int = 0               # сомнительных анкет (исключены из расчётов)
    last_letter: date | None = None      # дата самого свежего письма
    front_queue_date: date | None = None # самая поздняя постановка среди получивших письмо
    front_queue_time: str | None = None  # её время (если указано)
    slots_until: date | None = None      # до какой даты раздали записи в ВЦ в последних волнах
    slots_until_wave: date | None = None # дата письма волны, по которой посчитано


# ---------- кеш ----------
# Инвалидация: по TTL ИЛИ по числу новых анкет с момента расчёта — что раньше.

_CACHE: dict[tuple[str, str], tuple[float, Stats]] = {}
_WRITES: dict[tuple[str, str], int] = {}


def collect_cached(city: str, visa_type: str) -> Stats:
    key = (city, visa_type)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL and _WRITES.get(key, 0) < CACHE_MAX_WRITES:
        return hit[1]
    s = collect(city, visa_type)
    _CACHE[key] = (time.time(), s)
    _WRITES[key] = 0
    return s


def note_write(city: str, visa_type: str) -> None:
    key = (city, visa_type)
    _WRITES[key] = _WRITES.get(key, 0) + 1
    if _WRITES[key] >= CACHE_MAX_WRITES:
        invalidate(city, visa_type)


def invalidate(city: str, visa_type: str) -> None:
    _CACHE.pop((city, visa_type), None)
    _WRITES.pop((city, visa_type), None)


# ---------- расчёты ----------

def drop_outliers(
    counts: dict[date, int], today: date | None = None
) -> tuple[dict[date, int], dict[date, int]]:
    """Свежие даты с аномально малым числом анкет (< медианы окна / 5) — ошибки ввода."""
    today = today or date.today()
    window_start = today - timedelta(days=OUTLIER_WINDOW_DAYS)
    window = {d: c for d, c in counts.items() if d >= window_start}
    if len(window) < MIN_DATES_FOR_OUTLIERS:
        return counts, {}
    med = median(window.values())
    threshold = med / 5
    dropped = {d: c for d, c in window.items() if c < threshold}
    kept = {d: c for d, c in counts.items() if d not in dropped}
    return kept, dropped


def _filter_day_outliers(days: dict[date, int]) -> tuple[dict[date, int], dict[date, int]]:
    if len(days) < MIN_DATES_FOR_OUTLIERS:
        return days, {}
    med = median(days.values())
    threshold = med / 5
    kept = {d: c for d, c in days.items() if c >= threshold}
    dropped = {d: c for d, c in days.items() if c < threshold}
    return kept, dropped


def collect(city: str, visa_type: str, today: date | None = None) -> Stats:
    today = today or date.today()
    s = Stats(city=city, visa_type=visa_type)
    horizons: list[tuple[date, int]] = []
    month_totals: Counter = Counter()
    month_completed: Counter = Counter()
    queue_dates: list[date] = []
    passport_waits: list[int] = []
    slot_ends: dict[date, list[date]] = {}  # дата письма -> даты записи (в пределах slot_max_horizon)

    for row in db.reports_for(city, visa_type):
        s.total += 1
        if row["suspect"]:
            s.suspect_count += 1
            continue  # сомнительные анкеты в расчёты не идут
        qd = _d(row["queue_date"])
        queue_dates.append(qd)
        month = qd.strftime("%m.%Y")
        month_totals[month] += 1
        if row["outcome"] == "APPROVED":
            s.approved += 1
        elif row["outcome"] == "REFUSED":
            s.refused += 1
        if row["submit_date"] and row["passport_date"]:
            pw = (_d(row["passport_date"]) - _d(row["submit_date"])).days
            if pw >= 0:
                passport_waits.append(pw)
        if row["letter_date"]:
            ld = _d(row["letter_date"])
            s.completed.append((qd, ld))
            month_completed[month] += 1
            # фронт очереди: до кого дошли приглашения (по позиции постановки)
            key = (qd, row["queue_time"] or "")
            if s.front_queue_date is None or key > (s.front_queue_date, s.front_queue_time or ""):
                s.front_queue_date, s.front_queue_time = qd, row["queue_time"]
            if s.last_letter is None or ld > s.last_letter:
                s.last_letter = ld
            if row["slots"]:
                try:
                    pairs = json.loads(row["slots"])
                    first_slot = min(_d(pair[0]) for pair in pairs)
                    h = (first_slot - ld).days
                    if h >= 0:
                        horizons.append((ld, h))
                    # даты записи не раньше письма; будущие — не дальше slot_max_horizon(ld) от письма
                    # (защита от опечаток в месяце), уже прошедшие — принимаем как есть
                    max_h = slot_max_horizon(ld)
                    ends = [_d(x) for pair in pairs for x in pair
                            if (_d(x) - ld).days >= 0
                            and (_d(x) <= today or (_d(x) - ld).days <= max_h)]
                    if ends:
                        slot_ends.setdefault(ld, []).append(max(ends))
                except (ValueError, TypeError):
                    pass
        else:
            s.pending.append(qd)

    # до какой даты раздали записи в ВЦ: последняя волна, если в ней >= SLOT_MIN_ANKETS анкет
    # со слотами; иначе — две последние волны вместе
    if slot_ends:
        waves = sorted(slot_ends, reverse=True)
        chosen = waves[:1] if len(slot_ends[waves[0]]) >= SLOT_MIN_ANKETS else waves[:2]
        vals = [e for w in chosen for e in slot_ends[w]]
        if len(vals) >= SLOT_MIN_ANKETS:
            s.slots_until = max(vals)
            s.slots_until_wave = waves[0]

    raw_counts = Counter(ld for _, ld in s.completed)
    s.counts, s.outliers = drop_outliers(dict(raw_counts), today)
    s.invites_today = s.counts.get(today, raw_counts.get(today, 0))
    s.recent_7d = db.count_recent(city, visa_type, days=7)

    # медианное ожидание по свежим приглашениям (окно), фолбэк — по всем
    recent = [
        (ld - qd).days
        for qd, ld in s.completed
        if ld >= today - timedelta(days=WAIT_WINDOW_DAYS) and ld in s.counts
    ]
    all_waits = [(ld - qd).days for qd, ld in s.completed if ld in s.counts]
    if recent:
        s.median_wait = round(median(recent))
    elif all_waits:
        s.median_wait = round(median(all_waits))

    # скорость: текущее окно и предыдущее (для тренда)
    if s.counts:
        w1 = today - timedelta(days=VELOCITY_WINDOW_DAYS)
        w2 = today - timedelta(days=2 * VELOCITY_WINDOW_DAYS)
        s.velocity = sum(c for d, c in s.counts.items() if d > w1) / VELOCITY_WINDOW_DAYS
        s.velocity_prev = (
            sum(c for d, c in s.counts.items() if w2 < d <= w1) / VELOCITY_WINDOW_DAYS
        )

    # горизонт записи
    h1 = today - timedelta(days=HORIZON_WINDOW_DAYS)
    h2 = today - timedelta(days=2 * HORIZON_WINDOW_DAYS)
    cur = [h for ld, h in horizons if ld >= h1]
    prev = [h for ld, h in horizons if h2 <= ld < h1]
    if cur:
        s.horizon_median = round(median(cur))
    if prev:
        s.horizon_prev = round(median(prev))

    # фронт очереди по месяцам постановки
    ordered = sorted(month_totals, key=lambda m: (m[3:], m[:2]))[-MONTHS_SHOWN:]
    s.months = [(m, month_completed.get(m, 0), month_totals[m]) for m in ordered]

    # постановки: все месяцы + дни последнего активного месяца
    all_months = sorted(month_totals, key=lambda m: (m[3:], m[:2]))
    s.queue_months = [(m, month_totals[m]) for m in all_months]
    if queue_dates:
        last = max((qd.year, qd.month) for qd in queue_dates)
        s.active_month = f"{last[1]:02d}.{last[0]}"
        days = Counter(qd for qd in queue_dates if (qd.year, qd.month) == last)
        s.queue_days, s.queue_day_outliers = _filter_day_outliers(dict(days))

    # тренд медианы ожидания по неделям (последние 8 недель, недели с >=2 письмами)
    by_week: dict[date, list[int]] = {}
    for qd, ld in s.completed:
        if ld not in s.counts:
            continue
        week_start = ld - timedelta(days=ld.weekday())
        by_week.setdefault(week_start, []).append((ld - qd).days)
    for wk in sorted(by_week)[-8:]:
        waits = by_week[wk]
        if len(waits) >= 2:
            s.weekly_medians.append((wk.strftime("%d.%m"), round(median(waits))))

    if passport_waits:
        s.passport_median = round(median(passport_waits))

    s.forecast_wait = s.median_wait
    return s


def _trend_arrow(cur: float | None, prev: float | None) -> str:
    if cur is None or prev is None or prev == 0:
        return ""
    ratio = cur / prev
    if ratio >= 1.2:
        return " ↗ ускоряется"
    if ratio <= 0.8:
        return " ↘ замедляется"
    return " → стабильно"


def _bar(pct: float, width: int = 12) -> str:
    filled = round(pct / 100 * width)
    return "█" * filled + "░" * (width - filled)


# ---------- тексты ----------

def build_text(s: Stats, visa_label: str, today: date | None = None) -> str:
    today = today or date.today()
    lines = [f"📊 <b>{s.city} — {visa_label}</b>"]
    if s.total == 0:
        lines.append("")
        lines.append("Данных пока нет — станьте первым, кто заполнит анкету!")
        return "\n".join(lines)

    lines.append("")
    lines.append(
        f"Анкет <b>{s.total}</b> · ✉️ получили <b>{len(s.completed)}</b> · "
        f"⏳ ждут <b>{len(s.pending)}</b>"
    )
    lines.append("")
    if s.median_wait is not None:
        lines.append(f"⏱ Ожидание письма: <b>{s.median_wait} дн.</b> (медиана)")
    if s.velocity is not None:
        lines.append(
            f"🚀 Скорость: <b>~{s.velocity:.1f} приглашений/день</b>"
            f"{_trend_arrow(s.velocity, s.velocity_prev)}"
        )
    if s.slots_until:
        lines.append(
            f"📅 По последней волне записи в ВЦ раздавали до <b>{_fmt(s.slots_until)}</b>"
        )
    if s.horizon_median is not None:
        horizon = f"🗓 Слот после письма: ~<b>{s.horizon_median} дн.</b>"
        if s.horizon_prev is not None and s.horizon_prev != s.horizon_median:
            direction = "дальше" if s.horizon_median > s.horizon_prev else "ближе"
            horizon += f" (было {s.horizon_prev} — {direction})"
        lines.append(horizon)
    if s.passport_median is not None:
        lines.append(f"🛂 Паспорт после подачи: ~<b>{s.passport_median} дн.</b>")
    if s.approved or s.refused:
        lines.append(f"Результаты: ✅ <b>{s.approved}</b> · ❌ <b>{s.refused}</b>")
    if s.last_letter and s.front_queue_date:
        front = _fmt(s.front_queue_date)
        if s.front_queue_time:
            front += f" в {s.front_queue_time}"
        lines.append(
            f"📨 Последнее приглашение: письмо <b>{_fmt(s.last_letter)}</b> — "
            f"дошли до вставших <b>{front}</b>"
        )
    if s.invites_today:
        lines.append(f"🔥 Сегодня уже <b>{s.invites_today}</b> приглашений!")

    if s.counts:
        lines.append("")
        lines.append("📅 <b>Приглашения по датам</b>")
        shown = sorted(s.counts)[-LAST_DATES_SHOWN:]
        peak = max(s.counts[d] for d in shown)
        for d in shown:
            c = s.counts[d]
            lines.append(f"<code>{d.strftime('%d.%m')} {_bar(100 * c / peak, 10)} {c}</code>")
        if s.outliers:
            dropped = ", ".join(_fmt(d) for d in sorted(s.outliers))
            lines.append(f"<i>исключены как вероятные ошибки: {dropped}</i>")

    if s.months:
        lines.append("")
        lines.append("📈 <b>Фронт очереди</b> (% получивших письмо)")
        for month, done, total in s.months:
            pct = round(100 * done / total) if total else 0
            lines.append(f"<code>{month} {_bar(pct, 10)} {pct}% ({done}/{total})</code>")


    lines.append("")
    # наивная медиана по получившим убрана (бэктест 2026-12-06: оптимистична на ~17 дн.)
    km = km_forecast_wait(s.city, s.visa_type, today)
    if km is not None:
        eta_km = today + timedelta(days=km)
        lines.append(
            f"🔮 Встали сегодня → письмо ≈ <b>{_fmt(eta_km)}</b> (~{km} дн., "
            f"с учётом ещё ждущих — Каплан–Майер)"
        )
    else:
        lines.append("🔮 Для прогноза пока мало данных: нужны анкеты с письмами.")
    ff = front_forecast(s.city, s.visa_type, today, None, today)
    if ff.front is not None and ff.status != "nodata":
        fr = _fmt_front(ff.front, ff.speed)
        if ff.status == "stalled":
            lines.append(
                f"🏁 По скорости очереди: фронт стоит на <b>{fr}</b> уже ~{ff.stalled_weeks} нед. — "
                "прогноз этим методом пока невозможен."
            )
        elif ff.status == "passed":
            lines.append(f"🏁 По скорости очереди: приглашения уже дошли до <b>{fr}</b> — до сегодняшнего дня.")
        else:
            left = (ff.eta - today).days
            if left > FRONT_FAR_DAYS:
                tail = "<b>более 3 лет</b> — фронт практически стоит, прогноз этим методом бессмыслен"
            else:
                tail = f"≈ <b>{_fmt(ff.eta)}</b> (~{left} дн.)"
                if left > FRONT_MAX_DAYS:
                    tail += " — ориентир при нынешней скорости, так далеко прогноз неточен"
            lines.append(
                f"🏁 По скорости очереди: фронт <b>{fr}</b>, {_fmt_speed(ff.speed)} → "
                f"вставшим сегодня письмо {tail}"
            )

    footer = f"<i>Срез {_fmt(today)} · за 7 дней +{s.recent_7d} анкет"
    if s.suspect_count:
        footer += f" · исключено сомнительных: {s.suspect_count}"
    footer += f" · {BOT_TAG}</i>"
    lines.append(footer)
    return "\n".join(lines)


def km_forecast_wait(city: str, visa_type: str, today: date | None = None) -> int | None:
    """KM-медиана ожидания письма для среза город×виза (с учётом ещё ждущих, вышедшие
    из группы отброшены). None, если писем < KM_FORECAST_MIN_EVENTS или медиана не
    достигнута (данных недостаточно)."""
    today = today or date.today()
    rows = [r for r in db.reports_for_survival() if r["city"] == city]
    times, events = _survival_pairs(rows, db.left_user_ids(), today, visa_type)
    if sum(events) < KM_FORECAST_MIN_EVENTS:
        return None
    return _km_median(_km_curve(times, events))


FRONT_MIN_LETTERS = 8      # минимум писем (город×виза) для оценки скорости фронта
FRONT_MIN_WEEKS = 3        # минимум недель с письмами в окне регрессии
FRONT_REG_WEEKS = 4        # окно регрессии скорости, недель (бэктест 2026-12-06: 4 точнее 8 и 12)
FRONT_MIN_SPEED_H = 0.25   # часов очереди в неделю; ниже — «фронт стоит»
FRONT_MAX_DAYS = 180       # дальше этого дата даётся с оговоркой «ориентир», график не продлеваем
FRONT_FAR_DAYS = 3 * 365   # дальше этого дату не называем: при ~минутах в неделю выходят 2166-е годы


@dataclass
class FrontForecast:
    """Прогноз по скорости движения фронта очереди (докуда дошли приглашения).

    Фронт считается с точностью до времени постановки (в анкете есть часы), поэтому виден
    и медленный ход внутри одного дня (Минск/Шенген C ползёт по часам 8 июня)."""
    status: str                    # ok | passed | stalled | nodata
    front: datetime | None = None  # докуда дошли приглашения (дата+время постановки)
    speed: float = 0.0             # дней очереди за календарный день
    eta: date | None = None
    stalled_weeks: int = 0
    user_time_known: bool = True   # у пользователя указано время постановки
    letters: list = field(default_factory=list)   # [(момент постановки, дата письма)] — для графика
    weekly: list = field(default_factory=list)    # [(середина недели письма, фронт недели)]
    reg_from: date | None = None                  # с какой даты считалась скорость
    n_letters: int = 0                            # писем в срезе (без сомнительных)
    user_passed: bool = False                     # фронт уже прошёл постановку пользователя


def _queue_dt(qd: date, qt: str | None, default_h: int = 0) -> datetime:
    """Дата+время постановки; без времени — default_h часов (0 для писем: не завышать фронт)."""
    if qt:
        try:
            return datetime.combine(qd, datetime.strptime(qt[:5], "%H:%M").time())
        except ValueError:
            pass
    return datetime.combine(qd, datetime.min.time()) + timedelta(hours=default_h)


def front_forecast(city: str, visa_type: str, queue_date: date, queue_time: str | None = None,
                   today: date | None = None, rows=None) -> FrontForecast:
    """Фронт = макс. момент постановки (дата+время) среди получивших письмо (город×виза).
    Скорость — наклон недельного фронта (макс. постановка среди писем недели) за последние
    FRONT_REG_WEEKS. ETA для вставшего Q: today + (Q − фронт)/скорость. Сомнительные не учитываются."""
    today = today or date.today()
    now0 = datetime.combine(today, datetime.min.time())
    got: list[tuple[datetime, date]] = []
    for r in rows if rows is not None else db.reports_for_survival_times():
        if r["city"] != city or r["visa_type"] != visa_type or r["suspect"] or not r["letter_date"]:
            continue
        q, l = _try_d(r["queue_date"]), _try_d(r["letter_date"])
        if q and l and l >= q:
            got.append((_queue_dt(q, r["queue_time"]), l))
    if not got:
        return FrontForecast("nodata")
    front = max(q for q, _ in got)
    user_dt = _queue_dt(queue_date, queue_time, default_h=12)  # без времени — середина дня
    if len(got) < FRONT_MIN_LETTERS:  # фронт показать можно, скорость по такому числу писем — нет
        return FrontForecast("nodata", front=front, n_letters=len(got), user_passed=user_dt <= front)
    weeks: dict[date, datetime] = {}
    for q, l in got:
        wk = l - timedelta(days=l.weekday())
        weeks[wk] = max(weeks.get(wk, q), q)
    pts = sorted((wk + timedelta(days=3), q) for wk, q in weeks.items())
    cutoff = today - timedelta(weeks=FRONT_REG_WEEKS)
    reg = [p for p in pts if p[0] >= cutoff]
    if len(reg) < FRONT_MIN_WEEKS:
        reg = pts[-FRONT_MIN_WEEKS:]
    if len(reg) < FRONT_MIN_WEEKS:
        return FrontForecast("nodata", front=front, n_letters=len(got), user_passed=user_dt <= front)
    extra = dict(letters=got, weekly=pts, reg_from=reg[0][0], n_letters=len(got))
    xs = [(x - today).days for x, _ in reg]
    ys = [(y - now0).total_seconds() / 86400 for _, y in reg]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    var = sum((x - mx) ** 2 for x in xs)
    speed = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var if var else 0.0
    speed = max(speed, 0.0)
    last_adv = min(l for q, l in got if q == front)
    stalled_weeks = max(0, (today - last_adv).days // 7)
    if user_dt <= front:
        return FrontForecast("passed", front, speed, None, stalled_weeks, bool(queue_time), **extra)
    if speed * 7 * 24 < FRONT_MIN_SPEED_H:
        return FrontForecast("stalled", front, speed, None, stalled_weeks, bool(queue_time), **extra)
    gap_days = (user_dt - front).total_seconds() / 86400
    eta = today + timedelta(days=round(gap_days / speed))
    return FrontForecast("ok", front, speed, eta, stalled_weeks, bool(queue_time), **extra)


def _fmt_front(front: datetime, speed: float) -> str:
    """Фронт с часами, если очередь идёт медленнее ~2 дн. в неделю (движение внутри дня)."""
    if speed * 7 < 2 and front.time() != datetime.min.time():
        return f"{front:%d.%m.%Y} {front:%H:%M}"
    return f"{front:%d.%m.%Y}"


def _fmt_speed(speed: float) -> str:
    per_week_days = speed * 7
    if per_week_days >= 1:
        return f"~{per_week_days:.0f} дн. в неделю"
    hours = per_week_days * 24
    if hours >= 1:
        return f"~{hours:.0f} ч. в неделю"
    return f"~{hours * 60:.0f} мин. в неделю"


def front_forecast_lines(ff: FrontForecast, today: date) -> list[str]:
    """Строки для персонального прогноза по методу скорости фронта."""
    if ff.front is None:
        return []
    head = "По скорости движения очереди:"
    if ff.status == "nodata":
        fr = _fmt_front(ff.front, 0.0)
        tail = " Ваша очередь уже пройдена." if ff.user_passed else ""
        return [f"{head} приглашения дошли до вставших <b>{fr}</b>; писем по этому городу и типу визы "
                f"пока мало ({ff.n_letters}), скорость очереди не оцениваем.{tail}"]
    fr = _fmt_front(ff.front, ff.speed)
    hint = ("" if ff.user_time_known
            else " (укажите в анкете время постановки — прогноз станет точнее)")
    if ff.status == "passed":
        return [f"{head} приглашения уже дошли до вставших <b>{fr}</b> — ваша очередь пройдена, "
                f"письмо может прийти в ближайшую волну.{hint}"]
    if ff.status == "stalled":
        return [f"{head} фронт приглашений стоит на <b>{fr}</b> уже ~{ff.stalled_weeks} нед. — "
                "прогноз этим методом пока невозможен."]
    left = (ff.eta - today).days
    base = (f"{head} приглашения дошли до вставших <b>{fr}</b>, очередь продвигается "
            f"на {_fmt_speed(ff.speed)} → ")
    if left > FRONT_FAR_DAYS:
        return [base + f"до вашей очереди при такой скорости <b>более 3 лет</b> — фронт практически стоит, "
                f"прогноз этим методом бессмыслен.{hint}"]
    if left > FRONT_MAX_DAYS:
        return [base + f"до вашей очереди при такой скорости ≈ <b>{_fmt(ff.eta)}</b> (~{left} дн.) — "
                f"это ориентир: так далеко прогноз неточен, скорость очереди меняется.{hint}"]
    return [base + f"до вашей очереди ≈ <b>{_fmt(ff.eta)}</b> (~{left} дн.).{hint}"]


def render_front_speed_chart(city: str, visa_label: str, ff: FrontForecast, queue_date: date,
                             queue_time: str | None = None, today: date | None = None) -> str | None:
    """График к персональному прогнозу: письма (когда пришло → когда встал), недельный фронт,
    линия скорости и её продление до очереди пользователя (зелёная пунктирная линия — он сам)."""
    if ff.status == "nodata" or not ff.letters or not ff.weekly or ff.front is None:
        return None
    import matplotlib.dates as mdates
    today = today or date.today()
    user_dt = _queue_dt(queue_date, queue_time, default_h=12)
    fig, ax = _fig(6.0)
    _style(ax, f"{city} — {visa_label} · Докуда дошли приглашения")
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    # режим «внутри одного дня» (очередь ползёт по часам): ось Y — время, письма без времени не рисуем
    ys_all = [q for q, _ in ff.letters] + [user_dt, ff.front]
    intraday = (max(ys_all) - min(ys_all)).days < 2
    letters = ff.letters
    if intraday:
        letters = [(q, l) for q, l in ff.letters if q.time() != datetime.min.time()] or ff.letters
    ax.scatter([l for _, l in letters], [q for q, _ in letters], s=16, color=BLUE, alpha=0.55,
               zorder=3, label="письма участников: когда пришло → когда встал в очередь")
    ax.plot([x for x, _ in ff.weekly], [y for _, y in ff.weekly], color=INK, linewidth=1.6, zorder=4,
            label="фронт по неделям (докуда дошли приглашения)")
    red = "#d71437"
    x0 = ff.reg_from or ff.weekly[0][0]
    if ff.status == "ok" and ff.eta:
        x1 = min(ff.eta, today + timedelta(days=FRONT_MAX_DAYS))
    else:
        x1 = today + timedelta(days=45)

    def at(x: date) -> datetime:
        return ff.front + timedelta(days=ff.speed * (x - today).days)

    ax.plot([x0, today], [at(x0), ff.front], color=red, linewidth=2, zorder=5,
            label=f"скорость очереди: {_fmt_speed(ff.speed)}")
    ax.plot([today, x1], [ff.front, at(x1)], color=red, linewidth=2, linestyle="--", zorder=5,
            label="продление при той же скорости")
    ax.axhline(user_dt, color=GREEN, linewidth=1.5, linestyle="--", zorder=6,
               label=f"ваша постановка: {_fmt_front(user_dt, ff.speed)}")
    ax.axvline(today, color=INK2, linewidth=0.9, linestyle=":", zorder=2)
    ax.text(today, user_dt, " сегодня", color=INK2, fontsize=8, va="bottom", ha="left")
    if ff.status == "ok" and ff.eta and ff.eta <= today + timedelta(days=FRONT_MAX_DAYS):
        ax.scatter([ff.eta], [user_dt], s=70, color=GREEN, zorder=7, edgecolor=SURFACE, linewidth=1.2)
        ax.annotate(f"≈ {ff.eta:%d.%m}", (ff.eta, user_dt), xytext=(6, 8), textcoords="offset points",
                    color=GREEN, fontsize=9, fontweight="bold")
    elif ff.status == "ok" and ff.eta and (ff.eta - today).days <= FRONT_FAR_DAYS:
        ax.text(x1, user_dt, f"≈ {ff.eta:%d.%m.%Y} → ", color=GREEN, fontsize=9, fontweight="bold",
                va="bottom", ha="right")
    elif ff.status == "passed":
        ax.text(today, user_dt, "ваша очередь уже пройдена ", color=GREEN, fontsize=9,
                fontweight="bold", va="top", ha="right")
    elif ff.status == "stalled":
        ax.text(today, ff.front, f" фронт стоит ~{ff.stalled_weeks} нед.", color=red, fontsize=9, va="top")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=8))
    ax.yaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=7))
    if intraday:
        ax.yaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
        ax.set_ylabel(f"время постановки в очередь {ff.front:%d.%m.%Y}", color=INK2, fontsize=9)
        lo = min([q for q, _ in letters] + [user_dt, ff.front]); hi = max([q for q, _ in letters] + [user_dt, ff.front])
        pad = max((hi - lo) * 0.12, timedelta(minutes=20))
        ax.set_ylim(lo - pad, hi + pad)
    else:
        ax.yaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
        ax.set_ylabel("дата постановки в очередь", color=INK2, fontsize=9)
    ax.set_xlabel("календарная дата (когда пришло письмо)", color=INK2, fontsize=9)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.13), ncol=2, frameon=False, fontsize=8,
              labelcolor=INK2)
    ax.margins(x=0.03, y=0.08)
    return _save(fig, f"скорость — по последним {FRONT_REG_WEEKS} нед. · сомнительные анкеты исключены · срез {_fmt(today)}")


def render_front_overview_chart(city: str, visa_type: str, visa_label: str,
                                today: date | None = None) -> str | None:
    """Для /stats: докуда дошла очередь и как быстро идёт (общий вид, без личной линии).
    Письма, недельный фронт, линия скорости с продлением на 2 месяца, серая полоса ждущих."""
    today = today or date.today()
    ff = front_forecast(city, visa_type, today, None, today)
    if ff.status == "nodata" or not ff.letters or not ff.weekly or ff.front is None:
        return None
    import matplotlib.dates as mdates
    red = "#d71437"
    fig, ax = _fig(5.4)
    _style(ax, f"{city} — {visa_label} · Докуда дошла очередь")
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.scatter([l for _, l in ff.letters], [q for q, _ in ff.letters], s=16, color=BLUE, alpha=0.55,
               zorder=3, label="письма: когда пришло → когда встал в очередь")
    ax.plot([x for x, _ in ff.weekly], [y for _, y in ff.weekly], color=INK, linewidth=1.6, zorder=4,
            label="фронт по неделям (докуда дошли приглашения)")
    x0 = ff.reg_from or ff.weekly[0][0]
    x1 = today + timedelta(days=60)

    def at(x: date) -> datetime:
        return ff.front + timedelta(days=ff.speed * (x - today).days)

    ax.plot([x0, today], [at(x0), ff.front], color=red, linewidth=2, zorder=5,
            label=f"скорость очереди: {_fmt_speed(ff.speed)}")
    ax.plot([today, x1], [ff.front, at(x1)], color=red, linewidth=2, linestyle="--", zorder=5,
            label="продление при той же скорости")
    pend = sorted(_try_d(r["queue_date"]) for r in db.reports_for(city, visa_type)
                  if not r["suspect"] and not r["letter_date"] and _try_d(r["queue_date"]))
    if pend:
        top = datetime.combine(pend[-1], datetime.min.time())
        if top > ff.front:
            ax.axhspan(ff.front, top, color=NEUTRAL, alpha=0.35, zorder=1,
                       label=f"ещё ждут: {len(pend)} чел. (постановка {pend[0]:%d.%m}–{pend[-1]:%d.%m})")
    ax.axvline(today, color=INK2, linewidth=0.9, linestyle=":", zorder=2)
    ax.text(today, 0.98, " сегодня", color=INK2, fontsize=8, va="top",
            transform=ax.get_xaxis_transform())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=8))
    ax.yaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=7))
    ax.yaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    ax.set_xlabel("когда пришло письмо", color=INK2, fontsize=9)
    ax.set_ylabel("дата постановки в очередь", color=INK2, fontsize=9)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.14), ncol=2, frameon=False, fontsize=8,
              labelcolor=INK2)
    ax.margins(x=0.03, y=0.08)
    return _save(fig, f"фронт {_fmt_front(ff.front, ff.speed)} · скорость по последним {FRONT_REG_WEEKS} нед. · "
                      f"n = {ff.n_letters} писем · срез {_fmt(today)}")


# ---------- позиционный прогноз и согласованная оценка (/my) ----------
# Бэктест 2026-12-06 (12 недельных срезов 31.08–16.11, 2658 пришедших писем): медиана трёх методов
# (фронт за 4 нед., позиционный, Каплан–Майер) с привязкой к дню раздачи даёт ±14 дн. в 79% случаев
# против 61–66% у любого метода поодиночке; медианные методы сами по себе оптимистичны на 10–17 дн.

POS_RATE_WEEKS = 8   # темп писем для позиционного прогноза — за столько недель


@dataclass
class PairIndex:
    """Данные пары город×виза, подготовленные один раз: позиция любого пользователя считается
    бинарным поиском (вечерняя задача напоминаний обходит так всех подписчиков за доли секунды)."""
    letters: list[tuple[datetime, date]]   # (постановка, дата письма), без сомнительных
    pending: list[datetime]                # постановки ждущих, отсортированы
    front: datetime | None
    per_day: float                         # писем в день за POS_RATE_WEEKS


def build_pair_index(city: str, visa_type: str, today: date | None = None, rows=None) -> PairIndex:
    today = today or date.today()
    letters: list[tuple[datetime, date]] = []
    pending: list[datetime] = []
    for r in rows if rows is not None else db.reports_for_survival_times():
        if r["city"] != city or r["visa_type"] != visa_type or r["suspect"]:
            continue
        q = _try_d(r["queue_date"])
        if not q:
            continue
        qdt = _queue_dt(q, r["queue_time"])
        l = _try_d(r["letter_date"])
        if l and l >= q:
            letters.append((qdt, l))
        elif not l:
            pending.append(qdt)
    pending.sort()
    front = max((q for q, _ in letters), default=None)
    per_day = sum(1 for _, l in letters if l > today - timedelta(weeks=POS_RATE_WEEKS)) / (7 * POS_RATE_WEEKS)
    return PairIndex(letters, pending, front, per_day)


def wave_step(city: str, idx: PairIndex, today: date | None = None, waves: int = 6) -> float | None:
    """Типичное продвижение фронта за одну раздачу (дней очереди): медиана последних 4 ненулевых
    шагов между раздачами по расписанию округа. None — расписания нет или фронт не двигался."""
    today = today or date.today()
    for _label, group, _wd, interval, anchor in WAVE_GROUPS:
        if city in group:
            break
    else:
        return None
    k = (today - anchor).days // interval
    dates = [anchor + timedelta(days=interval * i) for i in range(k - waves + 1, k + 1) if i >= 0]
    fronts = []
    for w in dates:
        f = max((q for q, l in idx.letters if l <= w), default=None)
        if f:
            fronts.append(f)
    steps = [(b - a).total_seconds() / 86400 for a, b in zip(fronts, fronts[1:]) if b > a][-4:]
    return median(steps) if steps else None


@dataclass
class PositionForecast:
    eta: date | None          # None — темпа нет (писем за POS_RATE_WEEKS не было)
    ahead: int = 0            # ждущих по анкетам между фронтом и пользователем
    per_week: float = 0.0     # писем в неделю (город×виза)
    front: datetime | None = None
    passed: bool = False


def position_forecast(city: str, visa_type: str, queue_date: date, queue_time: str | None = None,
                      today: date | None = None, index: PairIndex | None = None) -> PositionForecast:
    """ETA по месту в очереди: сколько ждущих (по анкетам) стоит между фронтом и пользователем,
    делим на темп писем за последние POS_RATE_WEEKS. Сомнительные анкеты не учитываются."""
    today = today or date.today()
    idx = index or build_pair_index(city, visa_type, today)
    if idx.front is None:
        return PositionForecast(None)
    user_dt = _queue_dt(queue_date, queue_time, default_h=12)
    if user_dt <= idx.front:
        return PositionForecast(today, 0, idx.per_day * 7, idx.front, passed=True)
    ahead = bisect_right(idx.pending, user_dt) - bisect_right(idx.pending, idx.front)
    if idx.per_day <= 0:
        return PositionForecast(None, ahead, 0.0, idx.front)
    return PositionForecast(today + timedelta(days=round(ahead / idx.per_day)), ahead, idx.per_day * 7, idx.front)


def next_wave_date(city: str, d: date) -> date | None:
    """Ближайшая ожидаемая раздача приглашений не раньше d по расписанию округа (WAVE_GROUPS);
    None — город вне расписания."""
    for _label, group, _wd, interval, anchor in WAVE_GROUPS:
        if city in group:
            if d <= anchor:
                return anchor
            k = -(-(d - anchor).days // interval)  # ceil
            return anchor + timedelta(days=k * interval)
    return None


@dataclass
class Combined:
    """Согласованный прогноз: медиана дат трёх методов, привязанная к ближайшей раздаче."""
    main: date | None = None      # медиана методов (сырая дата)
    snapped: date | None = None   # ближайшая раздача не раньше main (или main, если расписания нет)
    lo: date | None = None
    hi: date | None = None
    passed: bool = False
    front_eta: date | None = None
    pos: PositionForecast | None = None
    km_eta: date | None = None
    ff: FrontForecast | None = None


def combined_forecast(city: str, visa_type: str, queue_date: date, queue_time: str | None = None,
                      today: date | None = None, ff: FrontForecast | None = None,
                      index: PairIndex | None = None, km: int | None = -1) -> Combined:
    today = today or date.today()
    ff = ff or front_forecast(city, visa_type, queue_date, queue_time, today)
    pos = position_forecast(city, visa_type, queue_date, queue_time, today, index)
    if km == -1:
        km = km_forecast_wait(city, visa_type, today)
    km_eta = queue_date + timedelta(days=km) if km is not None else None
    front_eta = ff.eta if ff.status == "ok" else (today if ff.status == "passed" else None)
    c = Combined(passed=pos.passed or ff.status == "passed", front_eta=front_eta, pos=pos, km_eta=km_eta, ff=ff)
    cands = sorted(max(x, today) for x in (front_eta, pos.eta, km_eta) if x)
    if not cands:
        return c
    c.main = cands[len(cands) // 2]
    c.lo, c.hi = cands[0], cands[-1]
    c.snapped = next_wave_date(city, c.main) or c.main
    return c


def build_personal_forecast(
    s: Stats,
    visa_label: str,
    queue_date: date,
    queue_time: str | None = None,
    today: date | None = None,
    ff: FrontForecast | None = None,
) -> str:
    today = today or date.today()
    c = combined_forecast(s.city, s.visa_type, queue_date, queue_time, today, ff)
    when = _fmt(queue_date) + (f" в {queue_time}" if queue_time else "")
    lines = [
        f"🔮 <b>Персональный прогноз: {s.city} — {visa_label}</b>",
        f"Постановка в очередь: <b>{when}</b> (в очереди уже {(today - queue_date).days} дн.)",
        "",
    ]
    pos = c.pos
    if pos and pos.front:
        line = f"📨 Приглашения дошли до вставших <b>{_fmt_front(pos.front, c.ff.speed if c.ff else 0.0)}</b>."
        if not c.passed:
            line += (f" Перед вами по анкетам ждут ещё <b>~{pos.ahead} чел.</b>, "
                     f"письма приходят по <b>~{pos.per_week:.0f} в неделю</b>.")
        lines.append(line)
    else:
        lines.append("📨 Писем по этому городу и типу визы в анкетах пока нет.")
    if not queue_time:
        lines.append("<i>Укажите в анкете время постановки — прогноз станет точнее.</i>")
    lines.append("")

    if c.passed:
        nxt = next_wave_date(s.city, today)
        tail = f", ожидаемую <b>{_fmt(nxt)}</b>" if nxt else ""
        lines.append(f"✅ <b>Приглашения уже дошли до вашей даты постановки</b> — письмо должно прийти "
                     f"в ближайшую раздачу{tail}.")
    elif c.main is None:
        lines.append("Оценки срока пока нет — мало анкет с полученными письмами по этому городу и типу визы.")
    elif (c.main - today).days > FRONT_FAR_DAYS:
        lines.append("📅 По всем методам до вашей очереди <b>более 3 лет</b> — фронт практически стоит, "
                     "прогноз сейчас бессмыслен.")
    else:
        when_main = c.snapped
        note = (f" — ближайшая ожидаемая раздача после расчётной даты {_fmt(c.main)}"
                if when_main != c.main else "")
        lines.append(f"📅 <b>Письмо ориентировочно: {_fmt(when_main)}</b> (~{(when_main - today).days} дн.){note}.")
        if c.lo != c.hi:
            hi = "более 3 лет" if (c.hi - today).days > FRONT_FAR_DAYS else _fmt(c.hi)
            lines.append(f"<i>Согласованная оценка трёх методов; разброс между ними: {_fmt(c.lo)} — {hi}.</i>")
    lines.append("")

    ff = c.ff
    if ff is None or ff.status == "nodata":
        f_line = "мало данных для оценки скорости"
    elif ff.status == "stalled":
        f_line = f"фронт стоит уже ~{ff.stalled_weeks} нед., оценки нет"
    elif ff.status == "passed":
        f_line = "ваша очередь уже пройдена"
    elif (ff.eta - today).days > FRONT_FAR_DAYS:
        f_line = "более 3 лет — фронт практически стоит"
    else:
        f_line = _fmt(ff.eta)
    lines.append(f"▸ по скорости движения фронта за {FRONT_REG_WEEKS} нед.: {f_line}")
    if pos is None or pos.front is None:
        p_line = "—"
    elif pos.passed:
        p_line = "ваша очередь уже пройдена"
    elif pos.eta is None:
        p_line = f"писем за последние {POS_RATE_WEEKS} нед. не было, оценки нет"
    else:
        p_line = _fmt(pos.eta)
    lines.append(f"▸ по вашему месту в очереди и темпу писем: {p_line}")
    if c.km_eta is None:
        k_line = "мало данных"
    elif c.km_eta <= today:
        k_line = "медианный срок уже прошёл"
    else:
        k_line = _fmt(c.km_eta)
    lines.append(f"▸ по срокам ожидания уже получивших (Каплан–Майер): {k_line}")
    lines.append("")
    lines.append("<i>Оценка по анкетам участников, не официальные данные VFS. На проверке по прошлым данным "
                 "на горизонте до 3 мес. ошибка укладывается в ±14 дней в 8 случаях из 10.</i>")
    if not c.passed:
        lines.append("🔔 Напомнить, когда очередь подойдёт, — /notify (бета, для участников группы)")
    return "\n".join(lines)


# ---------- прогноз раздач приглашений по городам ----------

_WD_FULL = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
_WD_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
WAVE_MAX_UPCOMING = 4   # сколько ближайших дат раздач показать
# Округа раздачи приглашений: города округа даются вместе одной волной.
# (подпись, города, день недели 0=Пн, интервал дней, якорь — реальная прошлая волна на этот день).
# Интервал кратен 7, якорь — на нужном дне недели, поэтому все волны попадают на этот день.
WAVE_GROUPS = [
    # якорь 07.09: после сдвига волны на пт 28.08 ритм пошёл 07.09 → 21.09 → 05.10 (старый якорь 17.08 давал 14.09/28.09)
    ("Минск, Гомель, Могилёв, Витебск", ["Минск", "Гомель", "Могилев", "Витебск"], 0, 14, date(2026, 9, 7)),
    # еженедельно по средам (30.09 волны не было, но с 07.10 ритм снова недельный — 2026-10-14)
    ("Гродно, Лида", ["Гродно", "Лида"], 2, 7, date(2026, 10, 7)),
    # раз в две недели; с 23.09 волна сдвинулась чт → ср → вт: 06.10 и 20.10 по вторникам (2026-10-21)
    ("Брест, Пинск, Барановичи", ["Брест", "Пинск", "Барановичи"], 1, 14, date(2026, 10, 20)),
]


def build_wave_forecast(cities: list[str], today: date | None = None) -> str | None:
    """Блок «сегодня/ближайшие раздачи приглашений» по фиксированному расписанию округов.

    Города одного округа выводятся вместе одной датой. День недели и интервал —
    из наблюдений (см. WAVE_GROUPS), фаза двухнедельных выровнена по якорю-волне.
    """
    today = today or date.today()
    active = set(cities)
    today_groups: list[str] = []
    upcoming: dict[date, list[str]] = {}
    for label, group_cities, _wd, interval, anchor in WAVE_GROUPS:
        if not any(c in active for c in group_cities):
            continue
        delta = (today - anchor).days
        if delta >= 0 and delta % interval == 0:
            today_groups.append(label)
            continue
        if delta < 0:
            nxt = anchor
        else:
            nxt = anchor + timedelta(days=((delta // interval) + 1) * interval)
        upcoming.setdefault(nxt, []).append(label)

    if not today_groups and not upcoming:
        return None
    lines = []
    if today_groups:
        lines.append(
            f"📬 <b>Сегодня ({_WD_FULL[today.weekday()]}) ожидается раздача приглашений:</b> "
            + "; ".join(today_groups) + "."
        )
    else:
        lines.append("📭 <b>Сегодня раздача приглашений обычно не ожидается.</b>")
    if upcoming:
        lines.append("📅 <b>Ближайшие ожидаемые раздачи:</b>")
        for nd in sorted(upcoming)[:WAVE_MAX_UPCOMING]:
            lines.append(f"• {nd.strftime('%d.%m')} ({_WD_SHORT[nd.weekday()]}) — {', '.join(upcoming[nd])}")
    return "\n".join(lines)


def _render_city_wait(title: str, entries: list[tuple[str, int, int | None]],
                      today: date) -> str | None:
    """Горизонтальные полосы: «по получившим (медиана)» для каждой строки + «с учётом
    ожидающих (KM)» там, где данных достаточно (km не None). Строки — города или визы."""
    if len(entries) < 2:
        return None
    entries = sorted(entries, key=lambda e: e[2] if e[2] is not None else e[1])
    n = len(entries)
    fig, ax = _fig(1.8 + 0.62 * n)
    _style(ax, title)
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    import numpy as _np
    y = _np.arange(n)
    h = 0.38
    ax.barh(y - h / 2, [nv for _, nv, _ in entries], height=h, color=BLUE,
            zorder=2, label="по получившим (медиана)")
    km_y = [i + h / 2 for i, (_, _, km) in enumerate(entries) if km is not None]
    km_v = [km for _, _, km in entries if km is not None]
    if km_v:
        ax.barh(km_y, km_v, height=h, color="#cc2b3a",
                zorder=2, label="с учётом ожидающих (KM)")
    xmax = max(max(nv, km or 0) for _, nv, km in entries)
    for i, (_, nv, km) in enumerate(entries):
        ax.text(nv + xmax * 0.015, i - h / 2, f"{nv}", va="center", color=INK, fontsize=8.5)
        if km is not None:
            ax.text(km + xmax * 0.015, i + h / 2, f"{km}", va="center", color="#cc2b3a", fontsize=8.5)
    ax.set_yticks(list(y))
    ax.set_yticklabels([c for c, _, _ in entries])
    ax.invert_yaxis()
    ax.set_xlim(0, xmax * 1.16)
    ax.set_xlabel("Дней ожидания приглашения")
    # города отсортированы по возрастанию → длинные полосы внизу, вверху справа
    # свободно; ставим легенду туда, чтобы не перекрывала полосы и подписи чисел
    ax.legend(loc="upper right", fontsize=8, framealpha=0.95)
    return _save(fig, f"срез {_fmt(today)} · KM (красная) — где данных достаточно")


QUEUE_LAUNCH = date(2026, 6, 8)  # старт верифицированного листа ожидания VFS


def _render_city_wait_front(label: str, entries: list[tuple[str, int, int | None, date]],
                            today: date) -> str | None:
    """Две панели для ежедневной сводки (одна картинка): слева — ожидание письма по городам
    (синяя «по получившим», красная KM), справа — докуда дошла очередь (дата постановки,
    до которой розданы приглашения). Порядок городов одинаковый."""
    if len(entries) < 2:
        return None
    import numpy as _np
    import matplotlib.dates as mdates
    entries = sorted(entries, key=lambda e: e[2] if e[2] is not None else e[1])
    n = len(entries)
    fig, (ax, bx) = plt.subplots(1, 2, figsize=(11.5, 2.4 + 0.62 * n), dpi=150,
                                 gridspec_kw={"width_ratios": [1, 1.05]})
    fig.patch.set_facecolor(SURFACE)
    y = _np.arange(n)
    # --- слева: дни ожидания ---
    _style(ax, f"{label} · ожидание письма, дней")
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    h = 0.38
    ax.barh(y - h / 2, [e[1] for e in entries], height=h, color=BLUE, zorder=2,
            label="по получившим (медиана)")
    km_y = [i + h / 2 for i, e in enumerate(entries) if e[2] is not None]
    km_v = [e[2] for e in entries if e[2] is not None]
    if km_v:
        ax.barh(km_y, km_v, height=h, color="#cc2b3a", zorder=2, label="с учётом ожидающих (KM)")
    xmax = max(max(e[1], e[2] or 0) for e in entries)
    for i, e in enumerate(entries):
        ax.text(e[1] + xmax * 0.015, i - h / 2, f"{e[1]}", va="center", fontsize=8.5, color=INK)
        if e[2] is not None:
            ax.text(e[2] + xmax * 0.015, i + h / 2, f"{e[2]}", va="center", fontsize=8.5, color="#cc2b3a")
    ax.set_yticks(list(y))
    ax.set_yticklabels([e[0] for e in entries])
    ax.invert_yaxis()
    ax.set_xlim(0, xmax * 1.16)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.07), ncol=2, fontsize=8, frameon=False)
    # --- справа: докуда дошла очередь ---
    _style(bx, "Докуда дошла очередь (дата постановки)")
    bx.grid(axis="y", visible=False)
    bx.grid(axis="x", color=GRID, linewidth=0.8)
    x0, x1 = mdates.date2num(QUEUE_LAUNCH), mdates.date2num(today)
    fronts = [mdates.date2num(e[3]) for e in entries]
    bx.barh(y, [x1 - x0 + 1] * n, left=x0, color=NEUTRAL, height=0.55, zorder=1, label="ещё ждут")
    bx.barh(y, [f - x0 for f in fronts], left=x0, color=BLUE, height=0.55, zorder=2,
            label="приглашения дошли до вставших…")
    for i, (e, f) in enumerate(zip(entries, fronts)):
        bx.text(f + 0.8, i, e[3].strftime("%d.%m"), va="center", fontsize=8.5, color=INK)
    bx.set_yticks(list(y))
    bx.set_yticklabels([e[0] for e in entries])
    bx.invert_yaxis()
    bx.set_xlim(x0, x1 + 1)
    bx.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    bx.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=0, interval=2))
    bx.legend(loc="upper center", bbox_to_anchor=(0.5, -0.07), ncol=2, fontsize=8, frameon=False)
    fig.text(0.02, 0.012, f"срез {_fmt(today)} · KM (красная) — где данных достаточно",
             color=INK2, fontsize=8)
    fig.text(0.985, 0.012, BOT_TAG, color=INK2, fontsize=8, ha="right")
    fig.tight_layout(rect=(0, 0.11, 1, 1))  # место под легенды и подпись
    return _save_fig(fig)


def wait_by_city_charts(
    cities: list[str], visa_types: dict[str, str], today: date | None = None
) -> list[tuple[str, str]]:
    """[(visa_key, png_path)] — по одному графику на тип визы: города × (по получившим
    vs с учётом ожидающих, KM).

    Город попадает на график, если у него есть медиана «по получившим»; KM-полоса
    добавляется только при >= WAIT_CHART_MIN_EVENTS писем и достигнутой медиане.
    Разрез «в целом по стране» не строится."""
    today = today or date.today()
    rows = db.reports_for_survival()
    left = db.left_user_ids()
    out: list[tuple[str, str]] = []
    for visa, label in visa_types.items():
        entries: list[tuple[str, int, int | None, date]] = []
        for city in cities:
            s = collect_cached(city, visa)
            if s.median_wait is None:
                continue  # нет ни одного письма — как и раньше пропускаем город
            rows_c = [r for r in rows if r["city"] == city]
            times, events = _survival_pairs(rows_c, left, today, visa)
            km = None
            if sum(events) >= WAIT_CHART_MIN_EVENTS:
                km = _km_median(_km_curve(times, events))
            # фронт: самая поздняя дата постановки среди получивших письмо (без сомнительных)
            fronts = [_try_d(r["queue_date"]) for r in rows_c
                      if r["visa_type"] == visa and r["letter_date"] and not r["suspect"]]
            fronts = [f for f in fronts if f]
            if not fronts:
                continue
            entries.append((city, s.median_wait, km, max(fronts)))
        path = _render_city_wait_front(label, entries, today)
        if path:
            out.append((visa, path))
    return out


def wait_by_visa_chart(
    city: str, visa_types: dict[str, str], today: date | None = None
) -> str | None:
    """PNG для города: по типам виз, синяя «по получившим (медиана)» vs красная
    «с учётом ожидающих (KM)». None, если у города <2 типов виз с данными."""
    today = today or date.today()
    rows_c = [r for r in db.reports_for_survival() if r["city"] == city]
    left = db.left_user_ids()
    entries: list[tuple[str, int, int | None]] = []
    for visa, label in visa_types.items():
        s = collect_cached(city, visa)
        if s.median_wait is None:
            continue
        times, events = _survival_pairs(rows_c, left, today, visa)
        km = None
        if sum(events) >= WAIT_CHART_MIN_EVENTS:
            km = _km_median(_km_curve(times, events))
        entries.append((label, s.median_wait, km))
    return _render_city_wait(f"{city} · Ожидание письма по типам виз", entries, today)


def render_wait_by_city_charts(
    cities: list[str], visa_types: dict[str, str], today: date | None = None
) -> list[str]:
    """Список путей PNG (для ежедневной рассылки в Telegram)."""
    return [p for _, p in wait_by_city_charts(cities, visa_types, today)]


def build_daily_summary(
    cities: list[str], visa_types: dict[str, str], today: date | None = None,
    with_rows: bool = True,
) -> str | None:
    """Текст ежедневной сводки. with_rows=False — только дата и расписание раздач:
    цифры по городам в этом режиме уходят на карточки-картинки (src/cards.py)."""
    today = today or date.today()
    lines = [f"📊 <b>Сводка очереди на {_fmt(today)}</b>", ""]
    forecast = build_wave_forecast(cities, today)
    if forecast:
        lines.append(forecast)
        lines.append("")
    has_data = False
    for city in cities:
        for visa, label in visa_types.items():
            s = collect_cached(city, visa)
            if s.total == 0:
                continue
            has_data = True
            if not with_rows:
                continue
            parts = []  # число анкет убрано (2026-10-01): читателю важны сроки и фронт
            if s.median_wait is not None:
                parts.append(f"медиана {s.median_wait} дн.")
            if s.slots_until:
                parts.append(f"записи в ВЦ до {s.slots_until.strftime('%d.%m')}")
            if s.front_queue_date:
                front = s.front_queue_date.strftime("%d.%m")
                if s.front_queue_time:
                    front += f" {s.front_queue_time}"
                parts.append(f"очередь дошла до <b><u>{front}</u></b>")
            lines.append(f"• <b>{city}, {label}</b>: {', '.join(parts) or 'писем пока нет'}")
    if not has_data:
        return None
    if with_rows:
        lines.append("")
    else:
        lines.append("🗂 <b>Очередь по городам и типам виз — на карточках ниже.</b>")
    lines.append(f"Подробнее и графики — {deep_link('stats', 'статистика в личке с ботом')}. {BOT_TAG}")
    return "\n".join(lines)


def _term_bucket(days: int) -> str:
    for limit, name in VISA_TERM_BUCKETS:
        if days <= limit:
            return name
    return "дольше"


_TERM_ORDER = [name for _, name in VISA_TERM_BUCKETS] + ["дольше"]


def _visa_terms(visa_types: dict[str, str]) -> list[tuple[str, list[int]]]:
    """[(подпись визы, сроки в днях)] по типам с >= VISA_TERM_MIN анкетами со сроком."""
    out = []
    for visa, label in visa_types.items():
        days = db.visa_days_for(visa)
        if len(days) >= VISA_TERM_MIN:
            out.append((label, days))
    return out


def visa_terms_text(visa_types: dict[str, str]) -> str | None:
    """«На какой срок дают визу» — по всем типам виз (вся страна), доли по корзинам срока."""
    data = _visa_terms(visa_types)
    if not data:
        return None
    lines = ["📅 <b>На какой срок дают визу</b>", ""]
    for label, days in data:
        cnt = Counter(_term_bucket(d) for d in days)
        parts = [f"{b} — {round(100 * cnt[b] / len(days))}%" for b in _TERM_ORDER if cnt.get(b)]
        lines.append(f"<b>{label}</b>: " + " · ".join(parts))
    lines.append("")
    lines.append("<i>Шенген C: «под поездку» — однократная на даты поездки; год/2 года — мультивиза. "
                 f"По анкетам участников с полученной визой ({sum(len(d) for _, d in data)}).</i>")
    return "\n".join(lines)


def render_visa_terms_chart(visa_types: dict[str, str]) -> str | None:
    """Стековые полосы: доля выданных виз по корзинам срока, на тип визы."""
    data = _visa_terms(visa_types)
    if not data:
        return None
    import numpy as _np
    colors = {"под поездку": "#c9dcf3", "1 месяц": "#9ec5f2", "3 месяца": "#6ea6e6",
              "полгода": "#3f86d6", "1 год": "#1f5fae", "2 года": "#123f78", "дольше": "#0b2a52"}
    fig, ax = _fig(1.9 + 0.7 * len(data))
    _style(ax, "На какой срок выдают визу")
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    y = _np.arange(len(data))
    left = _np.zeros(len(data))
    for b in _TERM_ORDER:
        vals = _np.array([100 * sum(1 for d in days if _term_bucket(d) == b) / len(days) for _, days in data])
        if not vals.any():
            continue
        ax.barh(y, vals, left=left, color=colors[b], label=b, height=0.6, zorder=2)
        for i, v in enumerate(vals):
            if v >= 10:
                ax.text(left[i] + v / 2, i, f"{v:.0f}%", va="center", ha="center", fontsize=8.5,
                        color=INK if b in ("под поездку", "1 месяц") else "white")
        left += vals
    ax.set_yticks(list(y))
    ax.set_yticklabels([label for label, _ in data])
    ax.invert_yaxis()
    ax.set_xlim(0, 100)
    ax.set_xlabel("% выданных виз")
    ax.legend(loc="lower center", bbox_to_anchor=(0.5, -0.32), fontsize=8, ncol=4, framealpha=0.95)
    return _save(fig, "по анкетам участников с полученной визой")


def jump_ahead(city: str, visa_type: str, queue_iso: str, queue_time: str | None,
               exclude_id: int | None = None) -> int:
    """Сколько человек, вставших в очередь раньше этой позиции, ещё ждут письма и остаются
    в группе. Большое число при полученном письме = анкета «выбилась вперёд мимо очереди»
    (чаще всего — опечатка в дате постановки)."""
    users = db.pending_ahead_users(city, visa_type, queue_iso, queue_time, exclude_id)
    left = db.left_user_ids()
    return sum(1 for u in users if u not in left)


def wait_suspicion(city: str, visa_type: str, queue_iso: str, letter_iso: str) -> tuple[bool, int, int | None]:
    """Правдоподобен ли срок ожидания письма.

    Возвращает (подозрительно, ожидание_дней, медиана_или_None).
    Подозрительно = ожидание < max(SUSPECT_MIN_DAYS, 25% медианы города).
    Пока медианы нет (мало данных) — не срабатывает.
    """
    wait = (_d(letter_iso) - _d(queue_iso)).days
    med = collect_cached(city, visa_type).median_wait
    if med is None:
        return False, wait, None
    threshold = max(SUSPECT_MIN_DAYS, round(med * SUSPECT_MEDIAN_FRACTION))
    return wait < threshold, wait, med


# ---------- алерт о всплеске ----------

def check_spike(city: str, visa_type: str, letter_iso: str, today: date | None = None) -> int | None:
    today = today or date.today()
    ld = _d(letter_iso)
    if (today - ld).days > 2:
        return None
    s = collect(city, visa_type, today)  # свежий расчёт, без кеша
    count = sum(1 for _, l in s.completed if l == ld)
    velocity = s.velocity or 0.0
    if count >= SPIKE_MIN_COUNT and count >= SPIKE_VELOCITY_FACTOR * velocity:
        return count
    return None


# ---------- графики ----------

def _style(ax, title: str) -> None:
    ax.set_facecolor(SURFACE)
    ax.set_title(title, color=INK, fontsize=12, loc="left", pad=12, fontweight="bold")
    ax.tick_params(colors=INK2, labelsize=9)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def _save_fig(fig) -> str:
    """PNG во временный файл + водяной знак vfsstats.by (см. src/watermark.py)."""
    tmp = NamedTemporaryFile(suffix=".png", delete=False)
    tmp.close()
    fig.savefig(tmp.name, facecolor=SURFACE)
    plt.close(fig)
    return watermark.stamp_file(tmp.name)


def _save(fig, footnote: str | None = None) -> str:
    if footnote:
        fig.text(0.055, 0.012, footnote, color=INK2, fontsize=8)
    fig.text(0.985, 0.012, BOT_TAG, color=INK2, fontsize=8, ha="right")
    fig.tight_layout(rect=(0, 0.045, 1, 1))
    return _save_fig(fig)


def _fig(h: float = 4.6):
    fig, ax = plt.subplots(figsize=(8.4, h), dpi=150)
    fig.patch.set_facecolor(SURFACE)
    return fig, ax


def render_front_chart(s: Stats, visa_label: str, today: date | None = None) -> str | None:
    """Фронт очереди: месяц постановки × (письмо получено | ещё ждут)."""
    today = today or date.today()
    if not s.months or all(t == 0 for _, _, t in s.months):
        return None
    months = [m for m, _, _ in s.months]
    done = [d for _, d, _ in s.months]
    wait = [t - d for _, d, t in s.months]

    fig, ax = _fig(4.0)
    _style(ax, f"{s.city} — {visa_label} · Фронт очереди по месяцам постановки")
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    y = range(len(months))
    ax.barh(y, done, color=BLUE, height=0.62, zorder=2, label="письмо получено")
    ax.barh(y, wait, left=[d + 0.4 for d in done], color=NEUTRAL, height=0.62,
            zorder=2, label="ещё ждут")
    xmax = max(d + w for d, w in zip(done, wait))
    for i, (d, w) in enumerate(zip(done, wait)):
        pct = round(100 * d / (d + w)) if d + w else 0
        ax.text(d + w + xmax * 0.03, i, f"{pct}% ({d} из {d + w})", va="center",
                color=INK, fontsize=9, fontweight="bold")
    ax.set_yticks(list(y))
    ax.set_yticklabels(months)
    ax.invert_yaxis()
    ax.set_xlim(0, xmax * 1.32)
    ax.legend(loc="lower right", frameon=False, fontsize=9, labelcolor=INK2)
    return _save(fig, f"до какого месяца «дошла» очередь · срез {_fmt(today)}")


def render_median_trend_chart(s: Stats, visa_label: str, today: date | None = None) -> str | None:
    """Тренд медианного ожидания письма по неделям."""
    today = today or date.today()
    if len(s.weekly_medians) < 3:
        return None
    labels = [w for w, _ in s.weekly_medians]
    med = [m for _, m in s.weekly_medians]

    fig, ax = _fig(4.0)
    _style(ax, f"{s.city} — {visa_label} · Медианное ожидание письма, по неделям")
    ax.plot(labels, med, color=BLUE, linewidth=2, marker="o", markersize=5, zorder=3)
    ax.text(len(labels) - 1, med[-1] - (max(med) - min(med) + 4) * 0.09,
            f"{med[-1]} дн.", color=INK, fontsize=10, fontweight="bold", ha="center")
    delta = med[-1] - med[0]
    word = "ускоряется" if delta < 0 else ("замедляется" if delta > 0 else "стабильна")
    ax.set_ylabel("дней от постановки до письма", color=INK2, fontsize=9)
    return _save(fig, f"очередь {word}: {delta:+d} дн. за период · срез {_fmt(today)}")


def charts_for(s: Stats, visa_label: str) -> list[str]:
    """Все доступные графики для /stats (пути к PNG)."""
    charts = [
        # «приглашения в ВЦ за 30 дней» убран (2026-09-30): волны видны в тексте сводки
        render_front_chart(s, visa_label),
        render_median_trend_chart(s, visa_label),
        render_front_overview_chart(s.city, s.visa_type, visa_label),
        # график «постановки в очередь по месяцам/дням» убран (2026-09-30): пользы не давал
    ]
    return [c for c in charts if c]


def render_city_ranking(
    visa_label: str, entries: list[tuple[str, int]], today: date | None = None
) -> str | None:
    """Рейтинг городов по медианному ожиданию (для ежедневной сводки)."""
    today = today or date.today()
    if len(entries) < 2:
        return None
    entries = sorted(entries, key=lambda e: e[1])
    fig, ax = _fig(1.4 + 0.5 * len(entries))
    _style(ax, f"{visa_label} · Медианное ожидание письма по городам")
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    y = range(len(entries))
    ax.barh(y, [m for _, m in entries], color=BLUE, height=0.62, zorder=2)
    xmax = max(m for _, m in entries)
    for i, (_, m) in enumerate(entries):
        ax.text(m + xmax * 0.02, i, f"{m} дн.", va="center", color=INK, fontsize=9)
    ax.set_yticks(list(y))
    ax.set_yticklabels([c for c, _ in entries])
    ax.invert_yaxis()
    ax.set_xlim(0, xmax * 1.15)
    return _save(fig, f"срез {_fmt(today)}")


# ---------- сроки ожидания приглашения (анализ выживаемости) ----------

_SURV_GROUPS = [("Все", None), ("Шенген C", "C_OTHER"), ("D (Work)", "D_WORK"), ("D (Other)", "D_OTHER")]
_SURV_COLORS = {"Все": BLUE, "Шенген C": "#e0871e", "D (Work)": GREEN, "D (Other)": "#cc2b3a"}


def _try_d(s):
    try:
        return _d(s)
    except (TypeError, ValueError):
        return None


def _survival_pairs(rows, left_ids, today, visa=None):
    """(times, events): событие=получил письмо (time=ожидание); цензор=ждёт и в группе
    (time=сегодня−постановка). Ждущие, ушедшие из группы, отбрасываются (мёртвые анкеты)."""
    times, events = [], []
    for r in rows:
        if r["suspect"]:
            continue
        if visa and r["visa_type"] != visa:
            continue
        q = _try_d(r["queue_date"])
        if not q:
            continue
        if r["letter_date"]:
            l = _try_d(r["letter_date"])
            if not l:
                continue
            w = (l - q).days
            if w >= 0:
                times.append(w); events.append(1)
        else:
            if r["user_id"] in left_ids:
                continue
            w = (today - q).days
            if w >= 0:
                times.append(w); events.append(0)
    return times, events


def _km_curve(times, events):
    """Каплан–Мейер: [(t, S(t))], S — доля ещё ожидающих."""
    data = sorted(zip(times, events))
    S = 1.0
    curve = [(0, 1.0)]
    for t in sorted({tt for tt, ee in data if ee == 1}):
        n_risk = sum(1 for tt, _ in data if tt >= t)
        d = sum(1 for tt, ee in data if tt == t and ee == 1)
        if n_risk:
            S *= (1 - d / n_risk)
        curve.append((t, S))
    return curve


def _completed_curve(times, events):
    """Эмпирическая CDF ожидания среди получивших письмо: [(t, доля 0..1)]."""
    ev = sorted(t for t, e in zip(times, events) if e == 1)
    n = len(ev)
    curve = [(0, 0.0)]
    for i, t in enumerate(ev, 1):
        curve.append((t, i / n))
    return curve


def _km_median(curve):
    for t, S in curve:
        if S <= 0.5:
            return t
    return None


def _render_wait(mode, rows, left_ids, today):
    fig, ax = _fig(5.0)
    title = ("Сроки получения приглашения — только по получившим письмо"
             if mode == "completed"
             else "Сроки получения приглашения по типам виз (Каплан–Мейер)")
    _style(ax, title)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    plotted = 0
    for label, vt in _SURV_GROUPS:
        times, events = _survival_pairs(rows, left_ids, today, vt)
        n_ev = sum(events)
        if n_ev < 3:
            continue
        if mode == "completed":
            curve = _completed_curve(times, events)
            xs = [p[0] for p in curve]; ys = [p[1] * 100 for p in curve]
        else:
            curve = _km_curve(times, events)
            xs = [p[0] for p in curve]; ys = [(1 - p[1]) * 100 for p in curve]
        ax.step(xs, ys, where="post", color=_SURV_COLORS.get(label, INK),
                linewidth=2, zorder=3, label=f"{label} (n={n_ev})")
        plotted += 1
    if not plotted:
        plt.close(fig)
        return None
    ax.set_xlabel("Дней с постановки в очередь")
    ax.set_ylabel("Получили приглашение, %")
    ax.set_ylim(0, 100)
    ax.legend(loc="lower right", fontsize=8, framealpha=0.9)
    return _save(fig, "оценка предварительная")


def _render_wait_compare(rows, left_ids, today):
    """Один график: «по получившим» vs «с учётом ожидающих (KM)» + медианы пунктиром."""
    times, events = _survival_pairs(rows, left_ids, today, None)
    if sum(events) < 5:
        return None
    comp = _completed_curve(times, events)
    km = _km_curve(times, events)
    naive = median([t for t, e in zip(times, events) if e == 1])
    km_med = _km_median(km)

    fig, ax = _fig(5.0)
    _style(ax, "Сроки приглашения: по получившим vs с учётом ожидающих")
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.step([p[0] for p in comp], [p[1] * 100 for p in comp], where="post",
            color=BLUE, linewidth=2, zorder=3, label="только по получившим")
    ax.step([p[0] for p in km], [(1 - p[1]) * 100 for p in km], where="post",
            color="#cc2b3a", linewidth=2, zorder=3, label="с учётом ожидающих (KM)")
    ax.axhline(50, color=NEUTRAL, ls="--", lw=1, zorder=1)
    ax.axvline(naive, color=BLUE, ls=":", lw=1.4, zorder=2)
    ax.text(naive, 94, f"медиана {naive:.0f} дн", color=BLUE, fontsize=8.5, ha="center")
    if km_med is not None:
        ax.axvline(km_med, color="#cc2b3a", ls=":", lw=1.4, zorder=2)
        ax.text(km_med, 86, f"медиана {km_med} дн", color="#cc2b3a", fontsize=8.5, ha="center")
    ax.set_xlabel("Дней с постановки в очередь")
    ax.set_ylabel("Получили приглашение, %")
    ax.set_ylim(0, 100)
    ax.legend(loc="lower right", fontsize=8, framealpha=0.9)
    return _save(fig, "оценка предварительная")


def render_wait_charts(today: date | None = None) -> list[str]:
    """Сравнительный график (получившие vs с ожидающими) + KM по типам виз."""
    today = today or date.today()
    rows = db.reports_for_survival()
    left = db.left_user_ids()
    out = []
    compare = _render_wait_compare(rows, left, today)
    if compare:
        out.append(compare)
    by_type = _render_wait("km", rows, left, today)
    if by_type:
        out.append(by_type)
    return out


def wait_summary_text(today: date | None = None) -> str | None:
    today = today or date.today()
    rows = db.reports_for_survival()
    left = db.left_user_ids()
    t, e = _survival_pairs(rows, left, today, None)
    n_ev = sum(e)
    if n_ev < 5:
        return None
    n_cens = len(e) - n_ev
    naive = median([tt for tt, ee in zip(t, e) if ee == 1])
    curve = _km_curve(t, e)
    km_med = _km_median(curve)

    def pct_at(day):
        val = 0.0
        for tt, S in curve:
            if tt <= day:
                val = (1 - S) * 100
        return round(val)

    km_txt = f"{km_med} дн" if km_med is not None else f">{max(t)} дн (не достигнута)"
    return (
        "⏳ <b>Сроки ожидания приглашения</b> (все типы виз)\n"
        f"• по получившим письмо: медиана <b>{naive:.0f} дн</b>\n"
        f"• с учётом ожидающих (Каплан–Мейер): медиана <b>{km_txt}</b>\n"
        f"• получили приглашение: к 40 дням ~{pct_at(40)}%, к 60 дням ~{pct_at(60)}%\n"
        f"<i>Наблюдений: {n_ev} с письмом + {n_cens} ожидающих. "
        "Данные молодые — оценка предварительная.</i>"
    )
