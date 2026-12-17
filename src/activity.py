"""Журнал действий пользователей и поиск «сканеров» функционала бота.

ActionMiddleware (outer, уровень Update) пишет по строке на каждое действие: команда в личке
или группе, нажатие кнопки (префикс callback-данных), ввод текста в личке, заявка на вступление.
Текст сообщений не сохраняется. Строки копятся в памяти и сбрасываются в таблицу `actions`
раз в FLUSH_SEC или при переполнении буфера; хранятся ACTIONS_KEEP_DAYS дней.

scan_candidates(day) — пользователи с профилем сканера: много действий и ни одной сохранённой
анкеты, либо несколько прогонов анкеты до даты постановки без сохранения, либо перебор разделов
/docs. activity_loop ежедневно в SCAN_REPORT_HOUR шлёт админу карточки за вчера с кнопками
«Забанить» / «Пропустить» (обработчики — admin_flow) и чистит старые строки."""
import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, TelegramObject, Update

from src import ban, db

log = logging.getLogger("activity")

FLUSH_SEC = 60
BUFFER_MAX = 200
ACTIONS_KEEP_DAYS = 30
SCAN_REPORT_HOUR = 8          # утренний отчёт админу за вчера (локальное время)
SCAN_MIN_PASSES = 4           # прогонов анкеты до даты постановки без сохранения
SCAN_MIN_DOCS = 6             # открытых разделов /docs (без меню/файлов) без сохранения
SCAN_MIN_CITIES = 5           # городов, просмотренных в /queue или /stale
SCAN_MIN_BREADTH = 15         # разных функций за день у того, у кого нет ни одной анкеты
# семейства действий, не говорящие о «сканировании»: шум навигации, ввод текста, заявка
_NOISE_FAMILIES = {"msg", "join", "captcha", "qpage", "lpage", "back", "qback", "sback",
                   "keep", "confirm", "pick", "/start"}
_DOCS_SKIP = {"menu", "file", "back"}   # cb:docs:<x>, не являющиеся разделом
# callback-префиксы, у которых важен и второй сегмент (раздел документов, город)
_DETAIL_PREFIXES = {"docs", "qcity", "lcity", "qvisa", "lvisa", "mgo"}

_buffer: list[tuple[int, str, str]] = []


def _kind(update: Update) -> tuple[int, str] | None:
    """(user_id, вид действия) или None, если действие не учитываем (болтовня в группе и т.п.)."""
    msg = update.message
    if msg is not None and msg.from_user is not None:
        text = msg.text or ""
        if text.startswith("/"):
            cmd = text.split(maxsplit=1)[0].split("@")[0].lower()
            return msg.from_user.id, cmd
        if msg.chat.type == "private":
            return msg.from_user.id, "msg"
        return None
    cq = update.callback_query
    if cq is not None and cq.data:
        parts = cq.data.split(":")
        keep = 2 if parts[0] in _DETAIL_PREFIXES and len(parts) > 1 else 1
        return cq.from_user.id, "cb:" + ":".join(parts[:keep])
    jr = update.chat_join_request
    if jr is not None:
        return jr.from_user.id, "join"
    return None


def record(user_id: int, kind: str) -> None:
    _buffer.append((user_id, kind, datetime.now(timezone.utc).isoformat(timespec="seconds")))
    if len(_buffer) >= BUFFER_MAX:
        flush()


def flush() -> int:
    if not _buffer:
        return 0
    rows, _buffer[:] = list(_buffer), []
    try:
        db.actions_add_many(rows)
    except Exception:
        log.exception("не удалось записать действия (%d строк)", len(rows))
    return len(rows)


class ActionMiddleware(BaseMiddleware):
    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        if isinstance(event, Update):
            try:
                hit = _kind(event)
                if hit:
                    uid, kind = hit
                    # забаненный: действие пишем с пометкой, апдейт дальше отбросит BanMiddleware
                    record(uid, "banned:" + kind if ban.is_banned(uid) else kind)
            except Exception:
                log.exception("ActionMiddleware")
        return await handler(event, data)


def banned_attempts(user_id: int, since: str) -> tuple[int, str | None]:
    """(попыток после бана, время последней в UTC-ISO) по журналу действий."""
    return db.banned_attempts(user_id, since)


# ---------- поиск сканеров ----------

@dataclass
class Candidate:
    user_id: int
    actions: int = 0
    kinds: set[str] = field(default_factory=set)
    first: str = ""
    last: str = ""
    passes: int = 0        # дошёл до даты постановки в НОВОЙ анкете (после start, не edit_start)
    edits: int = 0         # дошёл до даты постановки при правке своей анкеты
    starts: int = 0
    saved: int = 0
    docs: set[str] = field(default_factory=set)
    cities: set[str] = field(default_factory=set)
    families: set[str] = field(default_factory=set)   # разные функции без шума
    has_anketa: bool = False
    reasons: list[str] = field(default_factory=list)

    @property
    def span_min(self) -> int:
        if not self.first or not self.last:
            return 0
        return int((datetime.fromisoformat(self.last) - datetime.fromisoformat(self.first)).total_seconds() // 60)


def _day_range(day: date) -> tuple[str, str]:
    """Границы локальных суток в UTC-ISO (формат created_at в БД)."""
    start = datetime.combine(day, time()).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time()).astimezone(timezone.utc)
    return start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")


def _family(kind: str) -> str:
    """cb:qcity:Минск -> qcity, /stats -> /stats."""
    return kind.split(":")[1] if kind.startswith("cb:") else kind


def scan_candidates(day: date, admins: set[int] = frozenset()) -> list[Candidate]:
    """Признаки сканера: много прогонов анкеты без сохранения, обход многих городов или
    разделов /docs, либо (у того, кто ни разу не сохранял анкету) много РАЗНЫХ функций за день.
    Сырое число действий не считается: обычный человек листает очередь десятками страниц."""
    a, b = _day_range(day)
    cands: dict[int, Candidate] = {}
    for r in db.actions_between(a, b):
        c = cands.setdefault(r["user_id"], Candidate(r["user_id"]))
        c.actions += 1
        c.kinds.add(r["kind"])
        c.first = c.first or r["created_at"]
        c.last = r["created_at"]
        fam = _family(r["kind"])
        if fam not in _NOISE_FAMILIES:
            c.families.add(fam)
        if r["kind"].startswith("cb:docs:"):
            if r["kind"][8:] not in _DOCS_SKIP:
                c.docs.add(r["kind"][8:])
        elif r["kind"].startswith(("cb:qcity:", "cb:lcity:")):
            c.cities.add(r["kind"].split(":", 2)[2])
    editing: set[int] = set()   # кто сейчас в режиме правки (последний вход — edit_start)
    for r in db.events_between(a, b):   # ORDER BY id — хронологически
        c = cands.setdefault(r["user_id"], Candidate(r["user_id"]))
        if r["event"] == "queue_date":
            if r["user_id"] in editing:
                c.edits += 1
            else:
                c.passes += 1
        elif r["event"] == "start":
            c.starts += 1
            editing.discard(r["user_id"])
        elif r["event"] == "edit_start":
            editing.add(r["user_id"])
        elif r["event"] in ("saved_new", "saved_edit"):
            c.saved += 1
        if not c.first or r["created_at"] < c.first:
            c.first = r["created_at"]
        if r["created_at"] > c.last:
            c.last = r["created_at"]
    out = []
    banned = ban.banned_ids()
    with_anketa = db.report_user_ids()
    for c in cands.values():
        if c.user_id in admins or c.user_id in banned or c.saved:
            continue
        c.has_anketa = c.user_id in with_anketa
        if c.passes >= SCAN_MIN_PASSES:
            c.reasons.append(f"{c.passes} прогонов анкеты до даты постановки, не сохранил")
        if len(c.cities) >= SCAN_MIN_CITIES:
            c.reasons.append(f"просмотрел очередь {len(c.cities)} городов")
        if len(c.docs) >= SCAN_MIN_DOCS:
            c.reasons.append(f"открыл {len(c.docs)} разделов /docs")
        if not c.has_anketa and len(c.families) >= SCAN_MIN_BREADTH:
            c.reasons.append(f"{len(c.families)} разных функций за {c.span_min} мин, анкеты нет")
        if c.reasons:
            out.append(c)
    out.sort(key=lambda c: (-c.passes, -len(c.families), -c.actions))
    return out


def _fmt_local(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%H:%M")


def fmt_local_dt(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%d.%m %H:%M")


async def candidate_card(bot: Bot, c: Candidate, chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    name, member = f"<code>{c.user_id}</code>", "?"
    try:
        ch = await bot.get_chat(c.user_id)
        nick = f"@{ch.username}" if ch.username else (ch.full_name or "без имени")
        name = f"{nick} (<code>{c.user_id}</code>)"
    except Exception:
        pass
    try:
        m = await bot.get_chat_member(chat_id, c.user_id)
        member = {"left": "вышел", "kicked": "забанен", "member": "в группе",
                  "administrator": "админ", "creator": "владелец"}.get(m.status, m.status)
    except Exception:
        pass
    reps = db.reports_by_user(c.user_id)
    n_rep = len(reps)
    if reps:
        n_rep = f"{len(reps)} ({', '.join('#' + str(r['id']) for r in reps[:5])}" + (", …" if len(reps) > 5 else "") + ")"
    kinds = ", ".join(sorted(k for k in c.kinds if k != "msg")[:12])
    lines = [f"🔎 {name} — {member}, анкет: {n_rep}",
             f"{_fmt_local(c.first)}–{_fmt_local(c.last)} ({c.span_min} мин): действий {c.actions}, "
             f"функций {len(c.families)}, стартов {c.starts}, до даты постановки {c.passes} раз"
             + (f" (+{c.edits} при правке своей)" if c.edits else "") + f", сохранений {c.saved}"]
    if reps:
        lines.append(f"Анкеты: <code>/who {c.user_id}</code>")
    if kinds:
        lines.append(f"Что трогал: {kinds}")
    if c.cities:
        lines.append("Города в /queue: " + ", ".join(sorted(c.cities)))
    lines.append("Почему: " + "; ".join(c.reasons))
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚫 Забанить", callback_data=f"scan:ban:{c.user_id}"),
        InlineKeyboardButton(text="✅ Пропустить", callback_data=f"scan:skip:{c.user_id}"),
    ]])
    return "\n".join(lines), kb


async def send_scan_report(bot: Bot, day: date, admin_id: int, chat_id: int, admins: set[int]) -> int:
    cands = await asyncio.to_thread(scan_candidates, day, admins)
    if not cands:
        return 0
    await bot.send_message(admin_id, f"🕵️ <b>Подозрительная активность за {day:%d.%m}</b>: {len(cands)} чел.")
    for c in cands[:15]:
        text, kb = await candidate_card(bot, c, chat_id)
        await bot.send_message(admin_id, text, reply_markup=kb)
        await asyncio.sleep(0.3)
    return len(cands)


async def banned_knocks_text(bot: Bot, day: date) -> str | None:
    """«Забаненные стучались» за день: ник, попыток, последняя — или None, если никто."""
    a, b = _day_range(day)
    rows = db.banned_knocks(a, b)
    if not rows:
        return None
    lines = []
    for r in rows:
        name = f"<code>{r['user_id']}</code>"
        try:
            ch = await bot.get_chat(r["user_id"])
            name = f"@{ch.username}" if ch.username else (ch.full_name or name)
        except Exception:
            pass
        lines.append(f"• {name} — {r['n']} раз, последняя {_fmt_local(r['last'])}")
    return "🚪 <b>Забаненные стучались в бота</b>:\n" + "\n".join(lines)


async def activity_loop(bot: Bot, chat_id: int, admins: set[int]) -> None:
    """Раз в минуту сбрасывает буфер действий в БД; в SCAN_REPORT_HOUR — отчёт за вчера и чистка."""
    admin = os.environ.get("ADMIN_CHAT_ID")
    last_report: date | None = None
    while True:
        await asyncio.sleep(FLUSH_SEC)
        try:
            flush()
        except Exception:
            log.exception("flush actions")
        now = datetime.now()
        if now.hour == SCAN_REPORT_HOUR and last_report != now.date():
            last_report = now.date()
            try:
                pruned = db.actions_prune(ACTIONS_KEEP_DAYS)
                yday = now.date() - timedelta(days=1)
                n = await send_scan_report(bot, yday, int(admin), chat_id, admins) if admin else 0
                knocks = await banned_knocks_text(bot, yday) if admin else None
                if knocks:
                    await bot.send_message(int(admin), knocks)
                log.info("Отчёт о сканерах: кандидатов %d; удалено старых действий %d", n, pruned)
            except Exception:
                log.exception("Ошибка отчёта о сканерах")
