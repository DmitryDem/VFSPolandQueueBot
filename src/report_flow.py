"""Диалог-анкета сбора статистики очереди VFS (aiogram FSM) с публикацией в темы группы."""
import json
import logging
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src import db, stats

router = Router()
router.message.filter(F.chat.type == "private")

TOPICS = json.loads(
    (Path(__file__).resolve().parent.parent / "config" / "topics.json").read_text("utf-8")
)
CHAT_ID = TOPICS["chat_id"]
CITIES = list(TOPICS["cities"].keys())
INVITES_TOPIC = TOPICS.get("service_topics", {}).get("invites")

VISA_TYPES = {
    "D_OTHER": "Национальная D (Other)",
    "D_DRIVER": "Национальная D (Driver)",
    "D_WORK": "Национальная D (Work)",
    "D_KARTA": "Национальная D (Карта поляка)",
    "D_STUDENT": "Национальная D (Student)",
    "C_OTHER": "Шенген C (Other)",
}

# мульти-анкеты (групповая подача) — за фича-флагом в config/topics.json
MULTI_REPORTS = TOPICS.get("multi_reports", False)
MAX_REPORTS = TOPICS.get("max_reports_per_user", 5)
REPORT_COOLDOWN_DAYS = TOPICS.get("report_cooldown_days", 14)

# обезличенные метки заявителя при групповой подаче
LABEL_ROLES = ["Моя", "Партнёр", "Ребёнок", "Родитель"]

# дата запуска очереди VFS — раньше неё встать в очередь нельзя
QUEUE_START = date(2026, 6, 8)

DATE_RE = re.compile(r"^\s*(\d{1,2})[.](\d{1,2})[.](\d{4})\s*$")
PERIOD_RE = re.compile(
    r"^\s*(\d{1,2}[.]\d{1,2}[.]\d{4})\s*[-–—]\s*(\d{1,2}[.]\d{1,2}[.]\d{4})\s*$"
)

# приватная супергруппа: -100XXXXXXXXXX -> t.me/c/XXXXXXXXXX/...
CHAT_LINK_ID = str(CHAT_ID).removeprefix("-100")

BACK = "⬅️ Назад"


class Report(StatesGroup):
    label = State()
    city = State()
    visa_type = State()
    queue_date = State()
    queue_time = State()
    queue_num = State()
    letter_date = State()
    slots = State()
    submit_date = State()
    passport_date = State()
    outcome = State()
    visa_duration = State()
    confirm = State()


OUTCOME_LABELS = {"APPROVED": "✅ Виза получена", "REFUSED": "❌ В визе отказано"}

DURATION_RE = re.compile(
    r"^\s*(\d+)\s*(дн\w*|д|мес\w*|м|год\w*|лет|г)?\s*\.?\s*$", re.IGNORECASE
)


def parse_duration(text: str) -> int | None:
    """Срок визы -> дни. Понимает: «90», «90 дней», «6 месяцев», «1 год», «полгода»."""
    t = text.strip().lower()
    if t in ("год", "1 год", "годовая"):
        return 365
    if t == "полгода":
        return 180
    m = DURATION_RE.match(t)
    if not m:
        return None
    n, unit = int(m.group(1)), (m.group(2) or "д")
    if unit.startswith(("мес", "м")) and unit != "м.":
        days = n * 30
    elif unit.startswith(("год", "лет", "г")):
        days = n * 365
    else:
        days = n
    return days if 1 <= days <= 3650 else None


def fmt_duration(days: int | None) -> str:
    if not days:
        return "—"
    if days % 365 == 0:
        y = days // 365
        word = "год" if y == 1 else ("года" if 2 <= y <= 4 else "лет")
        return f"{y} {word}"
    if days % 30 == 0:
        m = days // 30
        word = "месяц" if m == 1 else ("месяца" if 2 <= m <= 4 else "месяцев")
        return f"{m} {word}"
    return f"{days} дн."


TIME_RE = re.compile(r"^\s*(\d{1,2})[:.](\d{2})\s*$")


def parse_time(text: str) -> str | None:
    m = TIME_RE.match(text)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh > 23 or mm > 59:
        return None
    return f"{hh:02d}:{mm:02d}"


def parse_date(text: str) -> date | None:
    m = DATE_RE.match(text)
    if not m:
        return None
    day, month, year = map(int, m.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_queue_num(text: str) -> str | None:
    """Первые 6 цифр номера очереди (префикс PLB и прочее игнорируем). None, если цифр < 6."""
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) < 6:
        return None
    return digits[:6]


def fmt(iso: str | None) -> str:
    if not iso:
        return "—"
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%d.%m.%Y")


def parse_slots(text: str) -> list[list[str]] | None:
    """Список дат/интервалов через запятую -> [["от","до"], ...] (ISO), по возрастанию."""
    tokens = [t.strip() for t in re.split(r"[,;]", text) if t.strip()]
    if not tokens:
        return None
    pairs: list[list[str]] = []
    for token in tokens:
        m = PERIOD_RE.match(token)
        if m:
            d1, d2 = parse_date(m.group(1)), parse_date(m.group(2))
        else:
            d1 = d2 = parse_date(token)
        if d1 is None or d2 is None:
            return None
        if d2 < d1:
            d1, d2 = d2, d1
        pairs.append([d1.isoformat(), d2.isoformat()])
    pairs.sort(key=lambda p: p[0])
    return pairs


def fmt_slots(slots: list[list[str]] | None) -> str:
    if not slots:
        return "—"
    parts = []
    for start, end in slots:
        parts.append(fmt(start) if start == end else f"{fmt(start)} – {fmt(end)}")
    return ", ".join(parts)


GROUP_LINK = "https://t.me/vfspolandstats"


def post_link(message_id: int) -> str:
    return f"https://t.me/c/{CHAT_LINK_ID}/{message_id}"


def post_kb(bot_username: str, city: str, visa_type: str) -> InlineKeyboardMarkup:
    """Кнопки под публикацией в теме: видны у каждого сообщения, а не только в закрепе."""
    idx = CITIES.index(city)
    base = f"https://t.me/{bot_username}?start="
    return _kb(
        [
            InlineKeyboardButton(text="📝 Анкета", url=f"{base}r_{idx}_{visa_type}"),
            InlineKeyboardButton(text="📊 Статистика", url=f"{base}s_{idx}_{visa_type}"),
            InlineKeyboardButton(text="🔮 Прогноз", url=f"{base}m_{idx}_{visa_type}"),
        ],
        [
            InlineKeyboardButton(text="📜 Очередь по постановке", url=f"{base}q_{idx}_{visa_type}"),
        ],
    )


def topic_id(city: str, visa_type: str) -> int | None:
    return TOPICS["cities"][city].get(visa_type)


def _kb(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def back_btn(target: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=BACK, callback_data=f"back:{target}")


def today_btn(step: str) -> list[InlineKeyboardButton]:
    """Кнопка «Сегодня» для шагов с датой: проходит те же проверки, что и ввод текстом."""
    return [InlineKeyboardButton(text="📅 Сегодня", callback_data=f"today:{step}")]


def city_kb() -> InlineKeyboardMarkup:
    rows, row = [], []
    for city in CITIES:
        row.append(InlineKeyboardButton(text=city, callback_data=f"city:{city}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def visa_kb(city: str) -> InlineKeyboardMarkup:
    # показываем только те категории, у которых есть тема в этом городе
    # (напр. D Карта поляка — только Гродно и Лида)
    rows = [
        [InlineKeyboardButton(text=label, callback_data=f"visa:{key}")]
        for key, label in VISA_TYPES.items()
        if topic_id(city, key)
    ]
    rows.append([back_btn("city")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def anon_btn(anon: bool) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text="🙂 Показывать мой ник" if anon else "🙈 Скрыть мой ник (Аноним №…)",
        callback_data="confirm:anon",
    )


def confirm_kb(anon: bool = False) -> InlineKeyboardMarkup:
    return _kb(
        [
            InlineKeyboardButton(text="✅ Всё верно", callback_data="confirm:yes"),
            InlineKeyboardButton(text="🔄 Заполнить заново", callback_data="confirm:restart"),
        ],
        [anon_btn(anon)],
        [back_btn("last")],
    )


def edit_offer_kb() -> InlineKeyboardMarkup:
    return _kb(
        [InlineKeyboardButton(text="✏️ Дополнить / исправить анкету", callback_data="edit:start")],
        [InlineKeyboardButton(text="❌ Ничего не менять", callback_data="edit:cancel")],
    )


def new_or_edit_kb() -> InlineKeyboardMarkup:
    return _kb(
        [InlineKeyboardButton(text="📝 Подать новую анкету", callback_data="new:start")],
        [InlineKeyboardButton(text="✏️ Дополнить предыдущую", callback_data="edit:start")],
        [InlineKeyboardButton(text="❌ Ничего не менять", callback_data="edit:cancel")],
    )


def keep_btn(step: str, label: str) -> list[InlineKeyboardButton]:
    """Кнопка «Оставить текущее значение» — появляется при дополнении анкеты."""
    return [InlineKeyboardButton(text=f"➡️ Оставить: {label}", callback_data=f"keep:{step}")]


# ---------- мульти-анкеты: метки и меню списка ----------

def next_label(role: str, existing: list[str]) -> str:
    """Обезличенная метка с автонумерацией: второй «Ребёнок» → «Ребёнок 2» и т.д."""
    same = [x for x in existing if x == role or (x or "").startswith(role + " ")]
    if not same:
        return role
    return f"{role} {len(same) + 1}"


def label_kb() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=r, callback_data=f"lbl:{r}")] for r in LABEL_ROLES]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def report_line(row) -> str:
    lbl = f"{row['label']} · " if row["label"] else ""
    status = "⏳ ждёт" if not row["letter_date"] else f"✉️ {fmt(row['letter_date'])}"
    return f"{lbl}{row['city']}, {VISA_TYPES[row['visa_type']]} — {status}"


def reports_menu_kb(rows: list, can_add: bool) -> InlineKeyboardMarkup:
    kb = []
    for r in rows:
        lbl = r["label"] or f"{r['city']}"
        kb.append([InlineKeyboardButton(
            text=f"✏️ {lbl}: {r['city']} {VISA_TYPES[r['visa_type']].split('(')[0].strip()}",
            callback_data=f"pick:{r['id']}",
        )])
    if can_add:
        kb.append([InlineKeyboardButton(text="➕ Добавить ещё анкету", callback_data="add:new")])
    kb.append([InlineKeyboardButton(text="❌ Закрыть", callback_data="edit:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def user_label(username: str | None, first_name: str, anon: bool = False,
               report_id: int | None = None) -> str:
    """Подпись автора. anon=True — ник скрыт: «Аноним №<id анкеты>» (узнаваемо, но без ника)."""
    if anon:
        return f"Аноним №{report_id}" if report_id else "Аноним"
    return f"@{username}" if username else first_name


def row_author(row) -> str:
    """Подпись автора по строке БД (учитывает флаг «скрыть ник»)."""
    try:
        anon = bool(row["anon"])
    except (KeyError, IndexError):
        anon = False
    return user_label(row["username"], "без ника", anon, row["id"])


SUSPECT_NOTE = (
    "⚠️ <i>Отмечено как сомнительное: срок ожидания аномально короткий. "
    "В статистике и прогнозах не учитывается.</i>"
)
ERROR_NOTE = (
    "❌ <i>Ошибка: дата постановки раньше запуска очереди "
    f"({QUEUE_START.strftime('%d.%m.%Y')}). В статистике не учитывается.</i>"
)
JUMP_NOTE = (
    "⚠️ <i>Отмечено как сомнительное: письмо пришло раньше, чем людям, вставшим в очередь "
    "до этой анкеты (мимо очереди). В статистике и прогнозах не учитывается.</i>"
)


ADMIN_NOTE = (
    "⚠️ <i>Отмечено администратором как сомнительное: данные анкеты не удалось подтвердить. "
    "В статистике и прогнозах не учитывается.</i>"
)
EARLY_NOTE = (
    "ℹ️ <i>Приглашение пришло раньше общей очереди. Чтобы не искажать прогноз остальным, "
    "анкета временно не учитывается в статистике и вернётся в неё автоматически, "
    "когда очередь дойдёт до её даты постановки.</i>"
)


def suspect_note(d: dict) -> str:
    """Текст пометки по причине: ранняя дата = точная ошибка; 'jump' = мимо очереди;
    'admin' = ручная пометка; иначе — аномально короткий срок."""
    if d.get("suspect_reason") == "jump":
        return JUMP_NOTE
    if d.get("suspect_reason") == "admin":
        return ADMIN_NOTE
    if d.get("suspect_reason") == "early":
        return EARLY_NOTE
    try:
        if datetime.strptime(d["queue_date"], "%Y-%m-%d").date() < QUEUE_START:
            return ERROR_NOTE
    except (KeyError, TypeError, ValueError):
        pass
    return SUSPECT_NOTE


def build_post_text(
    d: dict, username: str | None, first_name: str, edited: bool, suspect: bool = False
) -> str:
    """Текст публикации в теме города."""
    author = user_label(username, first_name, bool(d.get("anon")), d.get("report_id"))
    if d.get("label"):
        author += f" · 👥 {d['label']}"
    lines = [f"👤 {author}"]
    when = fmt(d["queue_date"])
    if d.get("queue_time"):
        when += f" в {d['queue_time']}"
    lines.append(f"⏳ Встал(а) в очередь: <b>{when}</b>")
    if d.get("queue_num"):
        lines.append(f"🔢 Номер очереди: <b>PLB {d['queue_num']}…</b>")
    if d.get("letter_date"):
        waited = (
            datetime.strptime(d["letter_date"], "%Y-%m-%d").date()
            - datetime.strptime(d["queue_date"], "%Y-%m-%d").date()
        ).days
        lines.append(f"📬 Письмо-приглашение: <b>{fmt(d['letter_date'])}</b> (ожидание {waited} дн.)")
    else:
        lines.append("📬 Письмо-приглашение: <b>ещё не пришло</b>")
    if d.get("slots"):
        lines.append(f"📆 Доступные даты записи: <b>{fmt_slots(d['slots'])}</b>")
    if d.get("submit_date"):
        lines.append(f"📄 Документы поданы: <b>{fmt(d['submit_date'])}</b>")
    if d.get("passport_date"):
        lines.append(f"🛂 Паспорт получен: <b>{fmt(d['passport_date'])}</b>")
    if d.get("outcome"):
        lines.append(f"<b>{OUTCOME_LABELS[d['outcome']]}</b>")
    if d.get("outcome") == "APPROVED" and d.get("visa_days"):
        lines.append(f"🎫 Виза на <b>{fmt_duration(d['visa_days'])}</b>")
    if suspect:
        lines.append(f"\n{suspect_note(d)}")
    if edited:
        lines.append("\n✏️ <i>обновлено</i>")
    return "\n".join(lines)


def row_to_data(row) -> dict:
    """Строка БД -> dict анкеты (как в FSM), для перерисовки поста/ленты."""
    try:
        anon = bool(row["anon"])
    except (KeyError, IndexError):
        anon = False
    return {
        "report_id": row["id"],
        "anon": anon,
        "city": row["city"],
        "visa_type": row["visa_type"],
        "queue_date": row["queue_date"],
        "queue_time": row["queue_time"],
        "queue_num": row["queue_num"],
        "letter_date": row["letter_date"],
        "slots": json.loads(row["slots"]) if row["slots"] else None,
        "submit_date": row["submit_date"],
        "passport_date": row["passport_date"],
        "outcome": row["outcome"],
        "visa_days": row["visa_days"],
        "label": row["label"],
        "suspect_reason": row["suspect_reason"],
    }


def build_post_text_from_row(row) -> tuple[str, str, str]:
    """(текст публикации, city, visa_type) из строки БД — для перерисовки модерацией."""
    data = {
        "report_id": row["id"],
        "anon": bool(row["anon"]) if "anon" in row.keys() else False,
        "city": row["city"],
        "visa_type": row["visa_type"],
        "queue_date": row["queue_date"],
        "queue_time": row["queue_time"],
        "queue_num": row["queue_num"],
        "letter_date": row["letter_date"],
        "slots": json.loads(row["slots"]) if row["slots"] else None,
        "submit_date": row["submit_date"],
        "passport_date": row["passport_date"],
        "outcome": row["outcome"],
        "visa_days": row["visa_days"],
        "label": row["label"],
        "suspect_reason": row["suspect_reason"],
    }
    text = build_post_text(
        data, row["username"], "без ника", edited=False, suspect=bool(row["suspect"])
    )
    return text, row["city"], row["visa_type"]


# ---------- шаги анкеты (используются и при движении вперёд, и по кнопке «Назад») ----------

async def _render(message: Message, text: str, kb: InlineKeyboardMarkup | None, edit: bool) -> None:
    if edit:
        await message.edit_text(text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


async def ask_city(message: Message, state: FSMContext, edit: bool = False, greet: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.city)
    intro = (
        "Привет! Я собираю статистику очереди на польскую визу (VFS Global, Беларусь), "
        "чтобы прогнозировать сроки ожидания.\n\n"
        if greet
        else ""
    )
    kb = city_kb()
    if data.get("city"):
        kb.inline_keyboard.append(keep_btn("city", data["city"]))
    await _render(message, intro + "В каком городе вы становились в очередь?", kb, edit)


async def ask_visa(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.visa_type)
    kb = visa_kb(data["city"])
    if data.get("visa_type") and topic_id(data["city"], data["visa_type"]):
        kb.inline_keyboard.insert(-1, keep_btn("visa", VISA_TYPES[data["visa_type"]]))
    await _render(message, f"Город: <b>{data['city']}</b>\n\nКакой тип визы?", kb, edit)


async def ask_queue_date(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.queue_date)
    rows = []
    if data.get("queue_date"):
        rows.append(keep_btn("queue", fmt(data["queue_date"])))
    rows.append(today_btn("queue"))
    rows.append([back_btn("visa")])
    await _render(
        message,
        f"Город: <b>{data['city']}</b>\n"
        f"Тип визы: <b>{VISA_TYPES[data['visa_type']]}</b>\n\n"
        "Когда вы встали в очередь VFS?\n"
        "✍️ Напишите дату сообщением в поле ввода внизу, например <b>15.03.2026</b> — или нажмите «Сегодня», если встали сегодня.",
        _kb(*rows),
        edit,
    )


async def ask_queue_time(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.queue_time)
    rows = []
    if data.get("queue_time"):
        rows.append(keep_btn("time", data["queue_time"]))
    rows.append([InlineKeyboardButton(text="🤷 Не помню / пропустить", callback_data="time:none")])
    rows.append([back_btn("queue")])
    await _render(
        message,
        f"Во сколько вы встали в очередь {fmt(data['queue_date'])}?\n"
        "✍️ Напишите время сообщением в поле ввода внизу, например <b>09:15</b>, или нажмите «Не помню».\n"
        "Это помогает понять позицию внутри дня, когда очередь долго стоит на одной дате.",
        _kb(*rows),
        edit,
    )


async def ask_queue_num(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.queue_num)
    rows = []
    if data.get("queue_num"):
        rows.append(keep_btn("qnum", f"PLB {data['queue_num']}…"))
    rows.append([InlineKeyboardButton(text="🤷 Пропустить", callback_data="qnum:none")])
    rows.append([back_btn("time")])
    await _render(
        message,
        "🔢 Ваш номер очереди? Он есть в письме/личном кабинете и начинается с "
        "<b>PLB</b>, например <code>PLB1234567890</code>.\n\n"
        "✍️ Напишите сообщением в поле ввода внизу только <b>первые 6 цифр</b> после PLB — в примере это "
        "<b>123456</b>. Весь номер вводить не нужно.\n\n"
        "<i>Поле необязательное. Эти цифры инкрементальны — по ним можно оценить "
        "общий размер очереди.</i>",
        _kb(*rows),
        edit,
    )


async def ask_letter_date(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.letter_date)
    rows = []
    if data.get("letter_date"):
        rows.append(keep_btn("letter", fmt(data["letter_date"])))
    rows.append(today_btn("letter"))
    rows.append([InlineKeyboardButton(text="📭 Письмо ещё не пришло", callback_data="letter:none")])
    rows.append([back_btn("qnum")])
    await _render(
        message,
        "Когда на почту пришло письмо с приглашением записаться в визовый центр?\n"
        "✍️ Напишите дату сообщением в поле ввода внизу, например <b>15.03.2026</b> — или нажмите кнопку, если письмо пришло сегодня или его ещё нет.",
        _kb(*rows),
        edit,
    )


async def ask_slots(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.slots)
    rows = []
    if data.get("slots"):
        rows.append(keep_btn("slots", fmt_slots(data["slots"])))
    rows.append([InlineKeyboardButton(text="🤷 Не помню / пропустить", callback_data="slots:none")])
    rows.append([back_btn("letter")])
    await _render(
        message,
        "Какие даты записи в визовый центр были доступны?\n"
        "✍️ Напишите их сообщением в поле ввода внизу — одну дату, период или несколько через запятую:\n"
        "• одна дата: <b>01.09.2026</b>\n"
        "• период: <b>01.09.2026-15.09.2026</b>\n"
        "• вместе: <b>01.09.2026, 05.09.2026, 10.09.2026-15.09.2026</b>",
        _kb(*rows),
        edit,
    )


async def ask_submit_date(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.submit_date)
    rows = []
    if data.get("submit_date"):
        rows.append(keep_btn("submit", fmt(data["submit_date"])))
    rows.append(today_btn("submit"))
    rows.append([InlineKeyboardButton(text="📄 Ещё не подавал(а)", callback_data="submit:none")])
    rows.append([back_btn("slots")])
    await _render(
        message,
        "Когда вы подали документы в визовый центр?\n"
        "✍️ Напишите дату сообщением в поле ввода внизу, например <b>15.03.2026</b> — или нажмите кнопку, если подали сегодня или подача ещё впереди.",
        _kb(*rows),
        edit,
    )


async def ask_passport_date(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.passport_date)
    rows = []
    if data.get("passport_date"):
        rows.append(keep_btn("passport", fmt(data["passport_date"])))
    rows.append(today_btn("passport"))
    rows.append([InlineKeyboardButton(text="⏳ Паспорт ещё не вернули", callback_data="passport:none")])
    rows.append([back_btn("submit")])
    await _render(
        message,
        "Когда вы получили паспорт обратно?\n"
        "✍️ Напишите дату сообщением в поле ввода внизу, например <b>15.03.2026</b> — или нажмите кнопку, если получили сегодня или паспорт ещё в визовом центре.",
        _kb(*rows),
        edit,
    )


async def ask_outcome(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.outcome)
    rows = []
    if data.get("outcome"):
        rows.append(keep_btn("outcome", OUTCOME_LABELS[data["outcome"]]))
    rows.append([InlineKeyboardButton(text="✅ Виза получена", callback_data="outcome:APPROVED")])
    rows.append([InlineKeyboardButton(text="❌ В визе отказано", callback_data="outcome:REFUSED")])
    rows.append([InlineKeyboardButton(text="⏳ Пока нет результата / пропустить", callback_data="outcome:none")])
    rows.append([back_btn("passport")])
    await _render(
        message,
        "Какой результат?\nЕсли решения по визе ещё нет — нажмите «Пропустить», "
        "анкету можно дополнить позже.",
        _kb(*rows),
        edit,
    )


async def ask_visa_duration(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    await state.set_state(Report.visa_duration)
    rows = []
    if data.get("visa_days"):
        rows.append(keep_btn("duration", fmt_duration(data["visa_days"])))
    rows.append([
        InlineKeyboardButton(text="90 дней", callback_data="dur:90"),
        InlineKeyboardButton(text="6 месяцев", callback_data="dur:180"),
    ])
    rows.append([
        InlineKeyboardButton(text="1 год", callback_data="dur:365"),
        InlineKeyboardButton(text="2 года", callback_data="dur:730"),
    ])
    rows.append([InlineKeyboardButton(text="🤷 Пропустить", callback_data="dur:none")])
    rows.append([back_btn("outcome")])
    await _render(
        message,
        "🎫 На какой срок выдана виза? (необязательно)\n"
        "Выберите вариант или введите свой: <b>45 дней</b>, <b>18 месяцев</b>, <b>1 год</b>",
        _kb(*rows),
        edit,
    )


# ---------- команды ----------

PAYLOAD_RE = re.compile(r"^r_(\d+)_([A-Z_]+)$")


def make_payload(city: str, visa_type: str) -> str:
    return f"r_{CITIES.index(city)}_{visa_type}"


def parse_payload(payload: str) -> tuple[str, str] | None:
    """Deep-link из темы группы -> (город, тип визы)."""
    m = PAYLOAD_RE.match(payload or "")
    if not m:
        return None
    idx, visa = int(m.group(1)), m.group(2)
    if idx >= len(CITIES) or visa not in VISA_TYPES:
        return None
    return CITIES[idx], visa


async def _entry_gate(
    message: Message,
    state: FSMContext,
    prefill: tuple[str, str] | None = None,
    user_id: int | None = None,
) -> bool:
    """True = у пользователя уже есть анкета, ему предложен выбор действий.

    До REPORT_COOLDOWN_DAYS дней — только исправление текущей анкеты,
    после — выбор: подать новую или исправить предыдущую.
    `user_id` передаётся, когда вход не из сообщения пользователя (кнопка):
    message тогда принадлежит боту и message.from_user — не тот человек.
    """
    uid = user_id or message.from_user.id
    if MULTI_REPORTS:
        return await _entry_gate_multi(message, state, uid, prefill)
    latest = db.find_latest(uid)
    if not latest:
        return False
    await state.update_data(editing_id=latest["id"])
    if prefill:
        await state.update_data(pending_city=prefill[0], pending_visa=prefill[1])
    created = datetime.fromisoformat(latest["created_at"])
    age_days = (datetime.now(timezone.utc) - created).days
    header = (
        "Ваша последняя анкета от "
        f"<b>{created.strftime('%d.%m.%Y')}</b> "
        f"({latest['city']}, {VISA_TYPES[latest['visa_type']]}).\n"
    )
    if age_days < REPORT_COOLDOWN_DAYS:
        await message.answer(
            header
            + "Пришло письмо, подали документы или получили паспорт? Дополните анкету — "
            "новые данные попадут в статистику. Ошиблись в датах — там же можно исправить.\n"
            f"(Полностью новая анкета — раз в {REPORT_COOLDOWN_DAYS} дней.)",
            reply_markup=edit_offer_kb(),
        )
    else:
        await message.answer(
            header + "Что хотите сделать?",
            reply_markup=new_or_edit_kb(),
        )
    return True


async def _entry_gate_multi(message, state, uid, prefill) -> bool:
    """Мульти-режим: у пользователя может быть несколько анкет.
    Показываем список + «добавить ещё» (в пределах лимита). Возврат True = меню показано."""
    rows = db.reports_by_user(uid)
    if prefill:
        await state.update_data(pending_city=prefill[0], pending_visa=prefill[1])
    if not rows:
        return False  # анкет нет — обычный старт новой (с шага метки)
    recent = db.count_recent_by_user(uid, REPORT_COOLDOWN_DAYS)
    can_add = len(rows) < MAX_REPORTS and recent < MAX_REPORTS
    # для автонумерации меток берём только анкеты за окно лимита
    await state.update_data(existing_labels=db.labels_recent_by_user(uid, REPORT_COOLDOWN_DAYS))
    head = f"У вас {len(rows)} анкет(ы). Выберите, что дополнить/исправить"
    if can_add:
        head += ", или добавьте ещё (напр. для семьи/пары):"
    else:
        head += f".\nЛимит — {MAX_REPORTS} анкет за {REPORT_COOLDOWN_DAYS} дней достигнут."
    await message.answer(head, reply_markup=reports_menu_kb(rows, can_add))
    return True


@router.callback_query(F.data.startswith("pick:"))
async def pick_report(callback: CallbackQuery, state: FSMContext) -> None:
    rid = int(callback.data.split(":", 1)[1])
    await state.update_data(editing_id=rid)
    await edit_start(callback, state)


@router.callback_query(F.data == "add:new")
async def add_new(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    city, visa = data.get("pending_city"), data.get("pending_visa")
    # метки за окно лимита — нумерация не тянется со старых поездок
    labels = db.labels_recent_by_user(callback.from_user.id, REPORT_COOLDOWN_DAYS)
    # лимит за окно — не даём превысить
    if db.count_recent_by_user(callback.from_user.id, REPORT_COOLDOWN_DAYS) >= MAX_REPORTS:
        await callback.answer(
            f"Лимит {MAX_REPORTS} анкет за {REPORT_COOLDOWN_DAYS} дней достигнут.", show_alert=True
        )
        return
    await state.clear()
    await state.update_data(existing_labels=labels, pending_city=city, pending_visa=visa)
    await ask_label(callback.message, state, edit=True)
    await callback.answer()


async def ask_label(message: Message, state: FSMContext, edit: bool = False) -> None:
    await state.set_state(Report.label)
    await _render(
        message,
        "Чья это анкета? (для групповой подачи — семья, пара)\n"
        "Выберите роль — так вы не перепутаете свои анкеты. Имена вводить не нужно.",
        label_kb(),
        edit,
    )


@router.callback_query(Report.label, F.data.startswith("lbl:"))
async def pick_label(callback: CallbackQuery, state: FSMContext) -> None:
    role = callback.data.split(":", 1)[1]
    data = await state.get_data()
    label = next_label(role, data.get("existing_labels", []))
    await state.update_data(label=label)
    city, visa = data.get("pending_city"), data.get("pending_visa")
    if city and visa:
        db.log_event(callback.from_user.id, "city")
        db.log_event(callback.from_user.id, "visa")
        await state.update_data(city=city, visa_type=visa)
        await ask_queue_date(callback.message, state, edit=True)
    else:
        await ask_city(callback.message, state, edit=True)
    await callback.answer()


@router.message(CommandStart(deep_link=True))
async def cmd_start_deeplink(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    parsed = parse_payload(command.args)
    if parsed is None:
        await cmd_start(message, state)
        return
    db.log_event(message.from_user.id, "start")
    if await _entry_gate(message, state, prefill=parsed):
        return
    city, visa = parsed
    if MULTI_REPORTS:
        # первая анкета в мульти-режиме: сначала метка, город/тип уже из темы
        await state.update_data(pending_city=city, pending_visa=visa, existing_labels=[])
        await ask_label(message, state)
        return
    # город и тип подставлены из темы — для воронки эти шаги пройдены
    db.log_event(message.from_user.id, "city")
    db.log_event(message.from_user.id, "visa")
    await state.update_data(city=city, visa_type=visa)
    await ask_queue_date(message, state)


@router.message(CommandStart())
@router.message(Command("report"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    db.log_event(message.from_user.id, "start")
    if await _entry_gate(message, state):
        return
    if MULTI_REPORTS:
        await state.update_data(existing_labels=[])
        await ask_label(message, state)
        return
    await ask_city(message, state, greet=True)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Анкета отменена. Начать заново — /report")


# ---------- редактирование ----------

@router.callback_query(F.data == "edit:cancel")
async def edit_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text("Хорошо, данные остаются без изменений. Если что — /report")
    await callback.answer()


@router.callback_query(F.data == "new:start")
async def new_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Новая анкета после истечения 14 дней (предыдущая остаётся в истории)."""
    data = await state.get_data()
    await state.clear()
    city, visa = data.get("pending_city"), data.get("pending_visa")
    if city and visa:
        # переход из темы группы: город и тип визы уже известны
        await state.update_data(city=city, visa_type=visa)
        await ask_queue_date(callback.message, state, edit=True)
    else:
        await ask_city(callback.message, state, edit=True)
    await callback.answer()


@router.callback_query(F.data == "edit:start")
async def edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("editing_id"):
        await callback.answer("Сессия устарела, отправьте /report", show_alert=True)
        return
    row = db.get_report(data["editing_id"])
    if row is None:
        await callback.answer("Анкета не найдена, отправьте /report", show_alert=True)
        return
    db.log_event(callback.from_user.id, "edit_start")
    # предзагружаем текущие данные: на каждом шаге появится кнопка «Оставить»
    await state.update_data(
        city=row["city"],
        visa_type=row["visa_type"],
        queue_date=row["queue_date"],
        queue_time=row["queue_time"],
        queue_num=row["queue_num"],
        letter_date=row["letter_date"],
        slots=json.loads(row["slots"]) if row["slots"] else None,
        submit_date=row["submit_date"],
        passport_date=row["passport_date"],
        outcome=row["outcome"],
        visa_days=row["visa_days"],
        label=row["label"],
        anon=bool(row["anon"]),
    )
    head = "Дополним анкету"
    if row["label"]:
        head += f" «{row['label']}»"
    head += (". На каждом шаге можно нажать «➡️ Оставить», чтобы не вводить заново "
             "то, что не изменилось, — и дойти до места, где появились новые данные.")
    await callback.message.edit_text(head)
    await ask_city(callback.message, state)
    await callback.answer()


# ---------- /funnel: воронка анкеты (только владелец) ----------

FUNNEL_STEPS = [
    ("start", "Вход в анкету"),
    ("city", "Выбрали город"),
    ("visa", "Выбрали тип визы"),
    ("queue_date", "Ввели дату постановки"),
    ("letter", "Прошли шаг письма"),
    ("saved_new", "✅ Сохранили новую анкету"),
]


@router.message(Command("funnel"))
async def cmd_funnel(message: Message, command: CommandObject) -> None:
    if message.from_user.id not in admin_ids():
        await message.answer("Команда доступна только администраторам группы.")
        return
    try:
        days = max(1, min(90, int(command.args))) if command.args else 7
    except ValueError:
        days = 7
    counts = db.funnel_counts(days)
    start = counts.get("start", 0)
    lines = [f"🔬 <b>Воронка анкеты за {days} дн.</b> (уникальные пользователи)", ""]
    if start == 0:
        lines.append("Событий пока нет — телеметрия копится с 24.07.2026.")
    else:
        for event, label in FUNNEL_STEPS:
            n = counts.get(event, 0)
            pct = f"{100 * n // start}%" if start else "—"
            lines.append(f"<code>{n:>4} · {pct:>4}</code>  {label}")
        lines.append("")
        lines.append(
            f"✏️ Дополнение анкет: начали {counts.get('edit_start', 0)}, "
            f"сохранили {counts.get('saved_edit', 0)}"
        )
        drop = [
            (FUNNEL_STEPS[i][1], counts.get(FUNNEL_STEPS[i][0], 0) - counts.get(FUNNEL_STEPS[i + 1][0], 0))
            for i in range(len(FUNNEL_STEPS) - 1)
        ]
        worst = max(drop, key=lambda x: x[1])
        if worst[1] > 0:
            lines.append(f"📉 Наибольшая потеря: после шага «{worst[0]}» (−{worst[1]})")
    await message.answer("\n".join(lines))


# ---------- кнопка «Оставить» (пропуск шага с сохранением значения) ----------

@router.callback_query(F.data.startswith("keep:"))
async def keep_value(callback: CallbackQuery, state: FSMContext) -> None:
    step = callback.data.split(":", 1)[1]
    data = await state.get_data()
    forward = {
        "city": ("city", ask_visa),
        "visa": ("visa_type", ask_queue_date),
        "queue": ("queue_date", ask_queue_time),
        "time": ("queue_time", ask_queue_num),
        "qnum": ("queue_num", ask_letter_date),
        "letter": ("letter_date", ask_slots),
        "slots": ("slots", ask_submit_date),
        "submit": ("submit_date", ask_passport_date),
        "passport": ("passport_date", ask_outcome),
    }
    if step == "outcome" and data.get("outcome"):
        if data["outcome"] == "APPROVED":
            await ask_visa_duration(callback.message, state, edit=True)
        else:
            await state.update_data(last_step="outcome")
            await state.set_state(Report.confirm)
            await show_summary(callback.message, state, edit=True)
        await callback.answer()
        return
    if step == "duration":
        await state.update_data(last_step="duration")
        await state.set_state(Report.confirm)
        await show_summary(callback.message, state, edit=True)
        await callback.answer()
        return
    if step in forward and data.get(forward[step][0]):
        funnel_event = {"city": "city", "visa": "visa", "queue": "queue_date", "letter": "letter"}.get(step)
        if funnel_event:
            db.log_event(callback.from_user.id, funnel_event)
        await forward[step][1](callback.message, state, edit=True)
        await callback.answer()
        return
    await callback.answer("Сессия устарела, отправьте /report", show_alert=True)


# ---------- кнопка «Назад» ----------

@router.callback_query(F.data.startswith("back:"))
async def go_back(callback: CallbackQuery, state: FSMContext) -> None:
    target = callback.data.split(":", 1)[1]
    data = await state.get_data()
    if target == "city":
        await ask_city(callback.message, state, edit=True)
    elif target == "visa" and data.get("city"):
        await ask_visa(callback.message, state, edit=True)
    elif target == "queue" and data.get("visa_type"):
        await ask_queue_date(callback.message, state, edit=True)
    elif target == "time" and data.get("queue_date"):
        await ask_queue_time(callback.message, state, edit=True)
    elif target == "qnum" and data.get("queue_date"):
        await ask_queue_num(callback.message, state, edit=True)
    elif target == "letter" and data.get("queue_date"):
        await ask_letter_date(callback.message, state, edit=True)
    elif target == "slots" and data.get("letter_date"):
        await ask_slots(callback.message, state, edit=True)
    elif target == "submit" and data.get("letter_date"):
        await ask_submit_date(callback.message, state, edit=True)
    elif target == "passport" and data.get("submit_date"):
        await ask_passport_date(callback.message, state, edit=True)
    elif target == "outcome" and data.get("passport_date"):
        await ask_outcome(callback.message, state, edit=True)
    elif target == "last" and data.get("queue_date"):
        # с экрана подтверждения — на последний пройденный шаг
        step = data.get("last_step")
        back_map = {
            "letter": ask_letter_date,
            "submit": ask_submit_date,
            "passport": ask_passport_date,
            "outcome": ask_outcome,
            "duration": ask_visa_duration,
        }
        await back_map.get(step, ask_letter_date)(callback.message, state, edit=True)
    else:
        await callback.answer("Сессия устарела, отправьте /report", show_alert=True)
        return
    await callback.answer()


# ---------- шаги вперёд ----------

@router.callback_query(Report.city, F.data.startswith("city:"))
async def pick_city(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(city=callback.data.split(":", 1)[1])
    db.log_event(callback.from_user.id, "city")
    await ask_visa(callback.message, state, edit=True)
    await callback.answer()


@router.callback_query(Report.visa_type, F.data.startswith("visa:"))
async def pick_visa(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(visa_type=callback.data.split(":", 1)[1])
    db.log_event(callback.from_user.id, "visa")
    await ask_queue_date(callback.message, state, edit=True)
    await callback.answer()


@router.message(Report.queue_date, F.text)
async def input_queue_date(message: Message, state: FSMContext) -> None:
    d = parse_date(message.text)
    if d is None:
        await message.answer("Не понял дату. Напишите её сообщением в формате ДД.ММ.ГГГГ, например 15.03.2026")
        return
    await apply_queue_date(message, state, d, message.from_user.id)


async def apply_queue_date(message: Message, state: FSMContext, d: date, user_id: int,
                           edit: bool = False) -> None:
    """Проверки и сохранение даты постановки — общие для ввода текстом и кнопки «Сегодня»."""
    if d > date.today():
        await message.answer("Дата постановки в очередь не может быть в будущем. Проверьте и введите ещё раз.")
        return
    if d < QUEUE_START:
        await message.answer(
            f"Очередь VFS запущена {QUEUE_START.strftime('%d.%m.%Y')} — встать раньше нельзя. "
            "Проверьте дату постановки и введите ещё раз."
        )
        return
    await state.update_data(queue_date=d.isoformat())
    db.log_event(user_id, "queue_date")
    await ask_queue_time(message, state, edit=edit)


@router.callback_query(Report.queue_time, F.data == "time:none")
async def queue_time_none(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(queue_time=None)
    await ask_queue_num(callback.message, state, edit=True)
    await callback.answer()


@router.message(Report.queue_time, F.text)
async def input_queue_time(message: Message, state: FSMContext) -> None:
    t = parse_time(message.text)
    if t is None:
        await message.answer("Не понял время. Напишите его сообщением в формате ЧЧ:ММ, например 09:15, или нажмите «Не помню / пропустить».")
        return
    await state.update_data(queue_time=t)
    await ask_queue_num(message, state)


@router.callback_query(Report.queue_num, F.data == "qnum:none")
async def queue_num_none(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(queue_num=None)
    await ask_letter_date(callback.message, state, edit=True)
    await callback.answer()


@router.message(Report.queue_num, F.text)
async def input_queue_num(message: Message, state: FSMContext) -> None:
    num = parse_queue_num(message.text)
    if num is None:
        await message.answer(
            "Нужны <b>первые 6 цифр</b> номера после PLB, например <b>123456</b> "
            "(из <code>PLB1234567890</code>). Напишите их сообщением ещё раз или нажмите «Пропустить»."
        )
        return
    await state.update_data(queue_num=num)
    await ask_letter_date(message, state)


@router.callback_query(Report.letter_date, F.data == "letter:none")
async def letter_none(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(
        letter_date=None, slots=None, submit_date=None, passport_date=None,
        outcome=None, last_step="letter", suspect_wait=False, suspect_reason=None,
    )
    db.log_event(callback.from_user.id, "letter")
    await state.set_state(Report.confirm)
    await show_summary(callback.message, state, edit=True)
    await callback.answer()


@router.message(Report.letter_date, F.text)
async def input_letter_date(message: Message, state: FSMContext) -> None:
    d = parse_date(message.text)
    if d is None:
        await message.answer(
            "Не понял дату. Напишите её сообщением в формате ДД.ММ.ГГГГ, например 15.03.2026, "
            "или нажмите кнопку «Письмо ещё не пришло»."
        )
        return
    await apply_letter_date(message, state, d, message.from_user.id)


async def apply_letter_date(message: Message, state: FSMContext, d: date, user_id: int,
                            edit: bool = False) -> None:
    """Проверки, детекторы аномалий и сохранение даты письма — общие для текста и кнопки «Сегодня»."""
    data = await state.get_data()
    if d > date.today():
        await message.answer(
            f"Дата письма в будущем ({d.strftime('%d.%m.%Y')}) — так не бывает. "
            f"Проверьте год: сегодня {date.today().strftime('%d.%m.%Y')}. Введите дату ещё раз."
        )
        return
    if d.isoformat() < data["queue_date"]:
        await message.answer("Дата письма раньше даты постановки в очередь — так не бывает. Проверьте и введите ещё раз.")
        return
    suspicious, wait, med = stats.wait_suspicion(
        data["city"], data["visa_type"], data["queue_date"], d.isoformat()
    )
    if suspicious:
        await state.update_data(pending_letter=d.isoformat())
        await message.answer(
            f"⚠️ По вашим датам ожидание письма — <b>{wait} дн.</b>, при типичных "
            f"для этого города ~{med} дн. Чаще всего так выходит из-за опечатки "
            "в месяце или годе.\n\nПроверьте даты постановки в очередь и письма.",
            reply_markup=_kb(
                [InlineKeyboardButton(text="✏️ Исправить даты", callback_data="swait:fix")],
                [InlineKeyboardButton(text="✅ Да, всё верно", callback_data="swait:ok")],
            ),
        )
        return
    # «мимо очереди»: письмо пришло, а вставшие раньше (и ещё в чате) всё ждут
    ahead = stats.jump_ahead(
        data["city"], data["visa_type"], data["queue_date"], data.get("queue_time"),
        exclude_id=data.get("editing_id"),
    )
    if ahead >= stats.JUMP_MIN_AHEAD:
        await state.update_data(pending_letter=d.isoformat(), jump_ahead=ahead)
        await message.answer(
            f"⚠️ По вашим данным письмо пришло раньше, чем <b>{ahead}</b> участникам, которые "
            "встали в очередь до вас и ещё ждут. Обычно так выходит из-за опечатки в дате "
            "постановки в очередь.\n\nПроверьте дату постановки и дату письма.",
            reply_markup=_kb(
                [InlineKeyboardButton(text="✏️ Исправить даты", callback_data="swait:fix")],
                [InlineKeyboardButton(text="✅ Да, всё верно", callback_data="sjump:ok")],
            ),
        )
        return
    await state.update_data(letter_date=d.isoformat(), suspect_wait=False, suspect_reason=None)
    db.log_event(user_id, "letter")
    await ask_slots(message, state, edit=edit)


@router.callback_query(Report.letter_date, F.data == "sjump:ok")
async def suspect_jump_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("pending_letter"):
        await callback.answer("Сессия устарела, отправьте /report", show_alert=True)
        return
    await state.update_data(
        letter_date=data["pending_letter"], pending_letter=None, suspect_wait=True, suspect_reason="jump",
    )
    db.log_event(callback.from_user.id, "letter")
    await ask_slots(callback.message, state, edit=True)
    await callback.answer()


@router.callback_query(Report.letter_date, F.data == "swait:fix")
async def suspect_wait_fix(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(pending_letter=None)
    await ask_letter_date(callback.message, state, edit=True)
    await callback.answer()


@router.callback_query(Report.letter_date, F.data == "swait:ok")
async def suspect_wait_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("pending_letter"):
        await callback.answer("Сессия устарела, отправьте /report", show_alert=True)
        return
    await state.update_data(
        letter_date=data["pending_letter"], pending_letter=None, suspect_wait=True, suspect_reason="short",
    )
    db.log_event(callback.from_user.id, "letter")
    await ask_slots(callback.message, state, edit=True)
    await callback.answer()


@router.callback_query(Report.slots, F.data == "slots:none")
async def slots_none(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(slots=None)
    await ask_submit_date(callback.message, state, edit=True)
    await callback.answer()


@router.message(Report.slots, F.text)
async def input_slots(message: Message, state: FSMContext) -> None:
    slots = parse_slots(message.text)
    if slots is None:
        await message.answer(
            "Не понял даты. Напишите их сообщением, например: <b>01.09.2026</b>, <b>01.09.2026-15.09.2026</b>, "
            "<b>01.09.2026, 10.09.2026-15.09.2026</b> — или нажмите «Не помню / пропустить»."
        )
        return
    await state.update_data(slots=slots)
    await ask_submit_date(message, state)


@router.callback_query(Report.submit_date, F.data == "submit:none")
async def submit_none(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(submit_date=None, passport_date=None, outcome=None, last_step="submit")
    await state.set_state(Report.confirm)
    await show_summary(callback.message, state, edit=True)
    await callback.answer()


@router.message(Report.submit_date, F.text)
async def input_submit_date(message: Message, state: FSMContext) -> None:
    d = parse_date(message.text)
    if d is None:
        await message.answer(
            "Не понял дату. Напишите её сообщением в формате ДД.ММ.ГГГГ, например 15.03.2026, "
            "или нажмите кнопку «Ещё не подавал(а)»."
        )
        return
    await apply_submit_date(message, state, d)


async def apply_submit_date(message: Message, state: FSMContext, d: date, edit: bool = False) -> None:
    data = await state.get_data()
    if d > date.today():
        await message.answer("Дата подачи в будущем — укажите фактическую дату или нажмите «Ещё не подавал(а)».")
        return
    if data.get("letter_date") and d.isoformat() < data["letter_date"]:
        await message.answer("Подача раньше письма-приглашения — так не бывает. Проверьте дату.")
        return
    await state.update_data(submit_date=d.isoformat())
    await ask_passport_date(message, state, edit=edit)


@router.callback_query(Report.passport_date, F.data == "passport:none")
async def passport_none(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(passport_date=None, outcome=None, last_step="passport")
    await state.set_state(Report.confirm)
    await show_summary(callback.message, state, edit=True)
    await callback.answer()


@router.message(Report.passport_date, F.text)
async def input_passport_date(message: Message, state: FSMContext) -> None:
    d = parse_date(message.text)
    if d is None:
        await message.answer(
            "Не понял дату. Напишите её сообщением в формате ДД.ММ.ГГГГ, например 15.03.2026, "
            "или нажмите кнопку «Паспорт ещё не вернули»."
        )
        return
    await apply_passport_date(message, state, d)


async def apply_passport_date(message: Message, state: FSMContext, d: date, edit: bool = False) -> None:
    data = await state.get_data()
    if d > date.today():
        await message.answer("Дата получения паспорта в будущем — проверьте и введите ещё раз.")
        return
    if data.get("submit_date") and d.isoformat() < data["submit_date"]:
        await message.answer("Паспорт вернули раньше подачи — так не бывает. Проверьте дату.")
        return
    await state.update_data(passport_date=d.isoformat())
    await ask_outcome(message, state, edit=edit)


@router.callback_query(F.data.startswith("today:"))
async def pick_today(callback: CallbackQuery, state: FSMContext) -> None:
    """«Сегодня» на шаге с датой: та же логика, что при вводе текстом, вопрос редактируется на месте."""
    step = callback.data.split(":", 1)[1]
    expected = {
        "queue": Report.queue_date, "letter": Report.letter_date,
        "submit": Report.submit_date, "passport": Report.passport_date,
    }
    if step not in expected or await state.get_state() != expected[step].state:
        await callback.answer("Кнопка устарела — отправьте /report заново", show_alert=True)
        return
    d = date.today()
    uid = callback.from_user.id
    if step == "queue":
        await apply_queue_date(callback.message, state, d, uid, edit=True)
    elif step == "letter":
        await apply_letter_date(callback.message, state, d, uid, edit=True)
    elif step == "submit":
        await apply_submit_date(callback.message, state, d, edit=True)
    else:
        await apply_passport_date(callback.message, state, d, edit=True)
    await callback.answer(d.strftime("%d.%m.%Y"))


@router.callback_query(Report.outcome, F.data.startswith("outcome:"))
async def pick_outcome(callback: CallbackQuery, state: FSMContext) -> None:
    outcome = callback.data.split(":", 1)[1]
    if outcome == "none":
        # результата ещё нет — сохраняем анкету без исхода, дополнить можно позже
        await state.update_data(outcome=None, visa_days=None, last_step="outcome")
        await state.set_state(Report.confirm)
        await show_summary(callback.message, state, edit=True)
        await callback.answer()
        return
    if outcome not in OUTCOME_LABELS:
        await callback.answer("Неизвестный вариант", show_alert=True)
        return
    if outcome == "APPROVED":
        await state.update_data(outcome=outcome)
        await ask_visa_duration(callback.message, state, edit=True)
    else:
        await state.update_data(outcome=outcome, visa_days=None, last_step="outcome")
        await state.set_state(Report.confirm)
        await show_summary(callback.message, state, edit=True)
    await callback.answer()


@router.callback_query(Report.visa_duration, F.data.startswith("dur:"))
async def pick_duration(callback: CallbackQuery, state: FSMContext) -> None:
    value = callback.data.split(":", 1)[1]
    days = None if value == "none" else int(value)
    await state.update_data(visa_days=days, last_step="duration")
    await state.set_state(Report.confirm)
    await show_summary(callback.message, state, edit=True)
    await callback.answer()


@router.message(Report.visa_duration, F.text)
async def input_duration(message: Message, state: FSMContext) -> None:
    days = parse_duration(message.text)
    if days is None:
        await message.answer(
            "Не понял срок. Примеры: <b>90 дней</b>, <b>6 месяцев</b>, <b>1 год</b> — "
            "или нажмите «Пропустить»."
        )
        return
    await state.update_data(visa_days=days, last_step="duration")
    await state.set_state(Report.confirm)
    await show_summary(message, state)


async def show_summary(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    when = fmt(data["queue_date"])
    if data.get("queue_time"):
        when += f" в {data['queue_time']}"
    label_line = f"👥 Заявитель: <b>{data['label']}</b>\n" if data.get("label") else ""
    text = (
        "Проверьте данные:\n\n"
        f"{label_line}"
        f"🏙 Город: <b>{data['city']}</b>\n"
        f"📄 Тип визы: <b>{VISA_TYPES[data['visa_type']]}</b>\n"
        f"⏳ Встал(а) в очередь: <b>{when}</b>\n"
        f"🔢 Номер очереди: <b>{('PLB ' + data['queue_num'] + '…') if data.get('queue_num') else '—'}</b>\n"
        f"📬 Письмо-приглашение: <b>{fmt(data.get('letter_date'))}</b>\n"
        f"📆 Доступные даты записи: <b>{fmt_slots(data.get('slots'))}</b>\n"
        f"📄 Подача документов: <b>{fmt(data.get('submit_date'))}</b>\n"
        f"🛂 Паспорт получен: <b>{fmt(data.get('passport_date'))}</b>\n"
        f"Результат: <b>{OUTCOME_LABELS.get(data.get('outcome'), '—')}</b>\n"
        f"🎫 Срок визы: <b>{fmt_duration(data.get('visa_days'))}</b>\n"
        f"👤 Подпись в теме: <b>{'Аноним №… (ник скрыт)' if data.get('anon') else 'ваш ник'}</b>"
    )
    await _render(message, text, confirm_kb(bool(data.get("anon"))), edit)


@router.callback_query(Report.confirm, F.data == "confirm:anon")
async def confirm_toggle_anon(callback: CallbackQuery, state: FSMContext) -> None:
    """Переключить «скрыть ник» прямо на экране подтверждения."""
    data = await state.get_data()
    await state.update_data(anon=not data.get("anon"))
    await show_summary(callback.message, state, edit=True)
    await callback.answer("Ник будет скрыт" if not data.get("anon") else "Ник будет показан")


@router.callback_query(Report.confirm, F.data == "confirm:restart")
async def confirm_restart(callback: CallbackQuery, state: FSMContext) -> None:
    editing_id = (await state.get_data()).get("editing_id")
    await state.clear()
    if editing_id:
        await state.update_data(editing_id=editing_id)
    await ask_city(callback.message, state, edit=True)
    await callback.answer()


@router.callback_query(Report.confirm, F.data == "confirm:yes")
async def confirm_yes(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    user = callback.from_user

    if data.get("editing_id"):
        await _apply_edit(callback, data, data["editing_id"])
        await state.clear()
        await callback.answer()
        return

    suspect = 1 if data.get("suspect_wait") else 0
    report_id = db.save_report(
        user_id=user.id,
        username=user.username,
        city=data["city"],
        visa_type=data["visa_type"],
        queue_date=data["queue_date"],
        queue_time=data.get("queue_time"),
        queue_num=data.get("queue_num"),
        letter_date=data.get("letter_date"),
        slots=json.dumps(data["slots"]) if data.get("slots") else None,
        submit_date=data.get("submit_date"),
        passport_date=data.get("passport_date"),
        outcome=data.get("outcome"),
        suspect=suspect,
        suspect_reason=data.get("suspect_reason") if suspect else None,
        visa_days=data.get("visa_days"),
        label=data.get("label"),
        anon=1 if data.get("anon") else 0,
    )
    data["report_id"] = report_id  # для подписи «Аноним №<id>»
    db.log_event(user.id, "saved_new")
    if suspect:
        await _notify_admin_suspect(callback.bot, report_id, data, user)
    tid = topic_id(data["city"], data["visa_type"])
    buttons = []
    if tid:
        me = await callback.bot.me()
        posted = await callback.bot.send_message(
            chat_id=CHAT_ID,
            message_thread_id=tid,
            text=build_post_text(
                data, user.username, user.first_name, edited=False, suspect=bool(suspect)
            ),
            reply_markup=post_kb(me.username, data["city"], data["visa_type"]),
        )
        db.set_message_id(report_id, posted.message_id)
        buttons.append(
            [InlineKeyboardButton(text="👀 Посмотреть публикацию", url=post_link(posted.message_id))]
        )
    buttons.append(
        [InlineKeyboardButton(
            text="🔮 Мой прогноз", callback_data=f"mgo:{data['city']}:{data['visa_type']}"
        )]
    )
    buttons.append([InlineKeyboardButton(text="💬 Перейти в группу", url=GROUP_LINK)])
    total = len(db.reports_for(data["city"], data["visa_type"]))
    when = fmt(data["queue_date"])
    if data.get("queue_time"):
        when += f" в {data['queue_time']}"
    day_n = (date.today() - datetime.strptime(data["queue_date"], "%Y-%m-%d").date()).days + 1
    letter = fmt(data["letter_date"]) if data.get("letter_date") else "ещё не пришло"
    await callback.message.edit_text(
        "✅ <b>Анкета засчитана — спасибо!</b>\n\n"
        f"🏙 {data['city']} · 📄 {VISA_TYPES[data['visa_type']]}\n"
        f"⏳ В очереди: <b>{when}</b> ({day_n}-й день)\n"
        f"📬 Письмо: <b>{letter}</b>\n"
        f"📆 Даты записи: <b>{fmt_slots(data.get('slots'))}</b>\n\n"
        f"Ваш вклад в статистику: по {data['city']} теперь <b>{total}</b> анкет — "
        "точность прогнозов растёт.\n"
        "Пришло письмо, подали документы, получили паспорт? Дополните анкету "
        "в любой момент: /report\n\n"
        "Обсуждение и вопросы — в группе, ваша анкета уже опубликована в теме города 👇",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    if data.get("letter_date"):
        await _announce_invite(
            callback.bot, report_id, data, user.username, user.first_name,
            posted.message_id if tid else None,
        )
    await _post_save_hooks(callback.bot, data["city"], data["visa_type"], data.get("letter_date"))
    await state.clear()
    await callback.answer()


def _admin_id() -> int | None:
    """Владелец: сюда приходят уведомления (сомнительные анкеты и т.п.)."""
    admin = os.environ.get("ADMIN_CHAT_ID")
    return int(admin) if admin else None


def admin_ids() -> set[int]:
    """Все, кому доступны админ-команды: владелец (ADMIN_CHAT_ID) + ADMIN_IDS (через запятую)."""
    ids = {a for a in [_admin_id()] if a}
    for tok in os.environ.get("ADMIN_IDS", "").replace(";", ",").split(","):
        tok = tok.strip()
        if tok.isdigit():
            ids.add(int(tok))
    return ids


async def _notify_admin_suspect(bot, report_id: int, data: dict, user) -> None:
    """Карточка сомнительной анкеты админу: удалить / оставить / доверять."""
    admin = _admin_id()
    if not admin:
        return
    wait = (
        datetime.strptime(data["letter_date"], "%Y-%m-%d")
        - datetime.strptime(data["queue_date"], "%Y-%m-%d")
    ).days
    if data.get("suspect_reason") == "jump":
        why = (f"письмо пришло раньше, чем <b>{data.get('jump_ahead', '?')}</b> вставшим ранее "
               "и ещё ждущим — мимо очереди; пользователь подтвердил даты")
    else:
        why = "пользователь подтвердил аномально короткий срок ожидания"
    try:
        await bot.send_message(
            chat_id=admin,
            text=(
                f"⚠️ <b>Сомнительная анкета #{report_id}</b> ({why}; в статистике не учитывается)\n\n"
                f"🏙 {data['city']} · {VISA_TYPES[data['visa_type']]}\n"
                f"👤 {user_label(user.username, user.first_name)} (id {user.id})\n"
                f"⏳ Очередь: {fmt(data['queue_date'])} → 📬 письмо: {fmt(data['letter_date'])} "
                f"= <b>{wait} дн.</b>\n\n"
                f"🔎 Карточка и пометки: <code>/who {report_id}</code>"
            ),
            reply_markup=_kb(
                [
                    InlineKeyboardButton(text="🗑 Удалить", callback_data=f"adm:del:{report_id}"),
                    InlineKeyboardButton(text="👌 Оставить", callback_data=f"adm:keep:{report_id}"),
                ],
                [InlineKeyboardButton(text="✅ Доверять (в статистику)", callback_data=f"adm:trust:{report_id}")],
            ),
        )
    except Exception:
        logging.getLogger("moderation").exception("не удалось отправить карточку админу")


@router.callback_query(F.data.startswith("adm:"))
async def admin_decision(callback: CallbackQuery) -> None:
    if callback.from_user.id not in admin_ids():
        await callback.answer("Кнопка только для администратора.", show_alert=True)
        return
    _, action, report_id = callback.data.split(":", 2)
    row = db.get_report(int(report_id))
    if row is None:
        await callback.message.edit_text(callback.message.html_text + "\n\n<i>анкета уже удалена</i>")
        await callback.answer()
        return
    if action == "del":
        if row["message_id"]:
            try:
                await callback.bot.delete_message(CHAT_ID, row["message_id"])
            except TelegramBadRequest:
                pass
        await _retire_invite(callback.bot, row)
        db.delete_report(row["id"])
        verdict = "🗑 анкета удалена (и из базы, и из темы)"
    else:
        if action == "trust":
            db.set_suspect(row["id"], 0)
            verdict = "✅ анкета включена в статистику, приписка снята"
        else:
            db.set_suspect(row["id"], 1)
            verdict = "👌 оставлена как сомнительная (вне статистики), приписка в публикации"
        # перерисовываем публикацию: приписка появляется/исчезает
        row = db.get_report(int(report_id))
        if row["message_id"]:
            text, city, visa = build_post_text_from_row(row)
            me = await callback.bot.me()
            try:
                await callback.bot.edit_message_text(
                    chat_id=CHAT_ID, message_id=row["message_id"], text=text,
                    reply_markup=post_kb(me.username, city, visa),
                )
            except TelegramBadRequest:
                pass
    stats.note_write(row["city"], row["visa_type"])
    await callback.message.edit_text(callback.message.html_text + f"\n\n<b>Решение:</b> {verdict}")
    await callback.answer("Готово")


async def _post_save_hooks(bot, city: str, visa_type: str, letter_iso: str | None) -> None:
    """После сохранения анкеты: сброс кеша статистики."""
    stats.note_write(city, visa_type)


def _invite_text_kb(data: dict, username: str | None, first_name: str, message_id: int | None):
    """Собирает текст и клавиатуру записи для ленты «Получили приглашение»."""
    try:
        waited = (
            datetime.strptime(data["letter_date"], "%Y-%m-%d").date()
            - datetime.strptime(data["queue_date"], "%Y-%m-%d").date()
        ).days
    except Exception:
        waited = None
    wtxt = f" (ждали {waited} дн.)" if waited is not None else ""
    when = fmt(data["queue_date"])
    if data.get("queue_time"):
        when += f" в {data['queue_time']}"
    lines = [
        "📬 <b>Пришло приглашение!</b>",
        f"🏙 {data['city']} · 📄 {VISA_TYPES.get(data['visa_type'], data['visa_type'])}",
        f"⏳ Очередь {when} → 📬 письмо {fmt(data['letter_date'])}{wtxt}",
    ]
    if data.get("queue_num"):
        lines.append(f"🔢 Номер очереди: PLB {data['queue_num']}…")
    if data.get("slots"):
        lines.append(f"📆 Доступные даты записи: {fmt_slots(data['slots'])}")
    # дальнейший цикл анкеты — запись дополняется на месте при каждом обновлении анкеты
    def _after(later: str | None, earlier: str | None) -> str:
        try:
            n = (datetime.strptime(later, "%Y-%m-%d") - datetime.strptime(earlier, "%Y-%m-%d")).days
        except Exception:
            return ""
        return f" (через {n} дн.)" if n >= 0 else ""
    if data.get("submit_date"):
        lines.append(f"📄 Документы поданы {fmt(data['submit_date'])}{_after(data['submit_date'], data['letter_date'])}")
    if data.get("passport_date"):
        lines.append(f"🛂 Паспорт получен {fmt(data['passport_date'])}{_after(data['passport_date'], data.get('submit_date'))}")
    if data.get("outcome") in OUTCOME_LABELS:
        res = OUTCOME_LABELS[data["outcome"]]
        if data["outcome"] == "APPROVED" and data.get("visa_days"):
            res += f" на {fmt_duration(data['visa_days'])}"
        lines.append(f"<b>{res}</b>")
    lines.append(f"👤 {user_label(username, first_name or 'без ника', bool(data.get('anon')), data.get('report_id'))}")
    kb = None
    if message_id:
        kb = _kb([InlineKeyboardButton(text="👀 Анкета", url=post_link(message_id))])
    return "\n".join(lines), kb


async def _retire_invite(bot, row) -> None:
    """Анкета удалена — убираем её запись из ленты «Получили приглашение».

    Удаляем сообщение (Telegram разрешает ботам только в первые 48 ч); если не вышло —
    хотя бы снимаем клавиатуру, чтобы кнопка «Анкета» не вела на удалённый пост.
    """
    try:
        inv = row["invite_msg_id"]
    except (KeyError, IndexError):
        inv = None
    if not INVITES_TOPIC or not inv:
        return
    try:
        await bot.delete_message(CHAT_ID, inv)
    except TelegramBadRequest:
        try:
            await bot.edit_message_reply_markup(chat_id=CHAT_ID, message_id=inv, reply_markup=None)
        except TelegramBadRequest:
            pass


async def _announce_invite(bot, report_id: int, data: dict, username: str | None,
                           first_name: str, message_id: int | None) -> None:
    """Первая публикация анкеты в тему-ленту «Получили приглашение» (один раз, при появлении письма)."""
    if not INVITES_TOPIC or not data.get("letter_date"):
        return
    text, kb = _invite_text_kb(data, username, first_name, message_id)
    try:
        posted = await bot.send_message(
            chat_id=CHAT_ID, message_thread_id=INVITES_TOPIC, text=text, reply_markup=kb,
        )
        db.mark_invite_announced(report_id, posted.message_id)
    except Exception:
        logging.getLogger("report_flow").exception(
            "не удалось опубликовать приглашение report=%s", report_id
        )


async def _update_invite(bot, invite_msg_id: int, data: dict, username: str | None,
                         first_name: str, message_id: int | None) -> None:
    """Обновляет уже опубликованную запись в ленте на месте (editMessageText, без нового поста)."""
    if not INVITES_TOPIC or not invite_msg_id or not data.get("letter_date"):
        return
    text, kb = _invite_text_kb(data, username, first_name, message_id)
    try:
        await bot.edit_message_text(
            chat_id=CHAT_ID, message_id=invite_msg_id, text=text, reply_markup=kb,
        )
    except TelegramBadRequest:
        pass  # «message is not modified» или сообщение удалено — не критично
    except Exception:
        logging.getLogger("report_flow").exception(
            "не удалось обновить запись в ленте msg=%s", invite_msg_id
        )


async def _apply_edit(callback: CallbackQuery, data: dict, editing_id: int) -> None:
    """Обновляет отчёт и сообщение бота в теме (или переносит его в другую тему)."""
    user = callback.from_user
    old = db.get_report(editing_id)
    if data.get("suspect_wait"):
        suspect, reason = 1, data.get("suspect_reason")
    elif data.get("letter_date") == old["letter_date"] and data["queue_date"] == old["queue_date"]:
        suspect, reason = old["suspect"] or 0, old["suspect_reason"]  # даты не менялись — статус сохраняем
    else:
        suspect, reason = 0, None
    db.update_report(
        report_id=editing_id,
        queue_date=data["queue_date"],
        queue_time=data.get("queue_time"),
        queue_num=data.get("queue_num"),
        letter_date=data.get("letter_date"),
        slots=json.dumps(data["slots"]) if data.get("slots") else None,
        submit_date=data.get("submit_date"),
        passport_date=data.get("passport_date"),
        outcome=data.get("outcome"),
        suspect=suspect,
        suspect_reason=reason if suspect else None,
        username=user.username,
        visa_days=data.get("visa_days"),
        label=data.get("label"),
        anon=1 if data.get("anon") else 0,
    )
    data["report_id"] = editing_id
    if suspect and not (old["suspect"] or 0):
        await _notify_admin_suspect(callback.bot, editing_id, data, user)
    new_text = build_post_text(
        data, user.username, user.first_name, edited=True, suspect=bool(suspect)
    )
    moved = old["city"] != data["city"] or old["visa_type"] != data["visa_type"]
    if moved:
        db.update_city_type(editing_id, data["city"], data["visa_type"])
    tid = topic_id(data["city"], data["visa_type"])

    me = await callback.bot.me()
    kb_post = post_kb(me.username, data["city"], data["visa_type"])
    final_message_id = old["message_id"]
    if moved or not old["message_id"]:
        if old["message_id"]:
            try:
                await callback.bot.delete_message(CHAT_ID, old["message_id"])
            except TelegramBadRequest:
                pass
        final_message_id = None
        if tid:
            posted = await callback.bot.send_message(
                chat_id=CHAT_ID, message_thread_id=tid, text=new_text, reply_markup=kb_post
            )
            db.set_message_id(editing_id, posted.message_id)
            final_message_id = posted.message_id
    else:
        try:
            await callback.bot.edit_message_text(
                chat_id=CHAT_ID, message_id=old["message_id"], text=new_text,
                reply_markup=kb_post,
            )
        except TelegramBadRequest:
            pass  # текст не изменился — не страшно

    rows_kb = []
    if final_message_id:
        rows_kb.append(
            [InlineKeyboardButton(text="👀 Посмотреть публикацию", url=post_link(final_message_id))]
        )
    rows_kb.append([InlineKeyboardButton(text="💬 Перейти в группу", url=GROUP_LINK)])
    kb = _kb(*rows_kb)
    db.log_event(user.id, "saved_edit")
    await callback.message.edit_text(
        "✅ Анкета обновлена, публикация в группе изменена.\n\nЕсли что-то ещё — /report",
        reply_markup=kb,
    )
    if moved:
        stats.note_write(old["city"], old["visa_type"])
    try:
        already_announced = old["invite_announced"] or 0
    except (KeyError, IndexError):
        already_announced = 0
    try:
        inv_msg = old["invite_msg_id"]
    except (KeyError, IndexError):
        inv_msg = None
    if data.get("letter_date"):
        # письмо появилось только сейчас (или флаг анонса стоит без записи в ленте — так было
        # у старых анкет после запуска ленты) — первая публикация в ленту
        if not already_announced or (not old["letter_date"] and not inv_msg):
            await _announce_invite(
                callback.bot, editing_id, data, user.username, user.first_name, final_message_id
            )
        elif inv_msg:
            # уже анонсировано и знаем id записи — обновляем её на месте (без нового поста)
            await _update_invite(
                callback.bot, inv_msg, data, user.username, user.first_name, final_message_id
            )
    await _post_save_hooks(callback.bot, data["city"], data["visa_type"], data.get("letter_date"))
