"""Админ-инструменты (личка администратора).

/stale — найти «мёртвые» анкеты: без письма, позади фронта своего города×визы, автор вышел
из чата. Сначала сводка: как понят фильтр и сколько анкет подходит, с кнопками «Показать» /
«Отмена» (защита от опечатки вроде «2д» вместо «2м»). Затем на каждую — карточка с кнопками
«Удалить» / «Оставить». Удаление повторяет ручной
флоу зачисток: пост в теме удаляется (или, если старше 48 ч, заменяется заглушкой без кнопок),
запись в ленте приглашений снимается, строка удаляется из БД, кеш статистики сбрасывается.
"""
import asyncio
import re
from dataclasses import dataclass
import logging
from datetime import date, datetime, timedelta

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src import activity, ban, db, stats
from src.report_flow import (CHAT_ID, CITIES, VISA_TYPES, _retire_invite, _update_invite, admin_ids, build_post_text_from_row,
                             fmt, post_kb, post_link, row_author, row_to_data, user_label)

log = logging.getLogger("admin")
router = Router()
router.message.filter(F.chat.type == "private")

TOMBSTONE = "⚠️ Анкета неактуальна — удалена."


def _is_admin(user_id: int) -> bool:
    return user_id in admin_ids()


def _d(iso: str) -> date:
    return datetime.strptime(iso[:10], "%Y-%m-%d").date()


ONLINE_WORDS = ("online", "онлайн", "chat", "чат", "в", "вчате", "here")
MONTH_DAYS = 30
_DAY_SUFFIX = ("д", "дн", "дней", "дня", "день", "d", "day", "days")
_MONTH_SUFFIX = ("м", "мес", "месяц", "месяца", "месяцев", "m", "mo", "month", "months")
# короткие имена типов виз для фильтра: /stale online 2д C
_VISA_ALIASES = {"c": ["C_OTHER"], "d": [k for k in VISA_TYPES if k.startswith("D_")],
                 "work": ["D_WORK"], "driver": ["D_DRIVER"], "other": ["D_OTHER"],
                 "student": ["D_STUDENT"], "karta": ["D_KARTA"], "кп": ["D_KARTA"]}


STALE_MAX_CARDS = 60          # больше карточек за раз не шлём — пусть уточнят фильтр
WHO_USER_ID_MIN = 1_000_000   # /who <число>: меньше — номер анкеты, больше — user_id Telegram
# подобранные /stale анкеты, ждущие подтверждения «Показать»: message_id сводки -> данные
_stale_pending: dict[int, dict] = {}


@dataclass
class StaleArgs:
    online: bool = False
    lag_days: int = 0          # минимальное отставание от фронта, дней очереди
    lag_text: str = ""         # « на ≥ 2 дн.» / « на ≥ 1 мес.»
    unit: str = "m"            # "d" — срок задан в днях, "m" — в месяцах
    visas: list[str] | None = None
    city: str | None = None


def _parse_stale_args(args: str | None) -> StaleArgs:
    """`/stale` — вышедшие; `/stale online` — в чате, отстали ≥ 1 мес.; число — месяцы (`2`, `2м`),
    с суффиксом «д»/«d» — дни (`2д`, `2 дн`); тип визы (`C`, `D`, `D_WORK`, `work`…) и город — фильтры.
    Пример: `/stale online 2д C Минск` — в чате, отстали ≥ 2 дней, Шенген C, Минск."""
    a = StaleArgs()
    toks = (args or "").replace(",", " ").split()
    num: int | None = None
    unit = "m"
    i = 0
    while i < len(toks):
        tok, low = toks[i], toks[i].lower()
        m = re.fullmatch(r"(\d+)\s*([a-zа-я]*)", low)
        if low in ONLINE_WORDS:
            a.online = True
        elif m:
            num = int(m.group(1))
            suf = m.group(2)
            if not suf and i + 1 < len(toks) and toks[i + 1].lower() in _DAY_SUFFIX + _MONTH_SUFFIX:
                suf = toks[i + 1].lower()
                i += 1
            unit = "d" if suf in _DAY_SUFFIX else "m"
        elif low in _VISA_ALIASES:
            a.visas = _VISA_ALIASES[low]
        elif tok.upper() in VISA_TYPES:
            a.visas = [tok.upper()]
        else:
            city = next((c for c in CITIES if c.lower() == low or c.lower().replace("ё", "е") == low.replace("ё", "е")), None)
            if city:
                a.city = city
        i += 1
    if num is None and a.online:
        num = 1
    if num:
        a.lag_days = num if unit == "d" else num * MONTH_DAYS
        a.lag_text = f" на ≥ {num} {'дн.' if unit == 'd' else 'мес.'}"
        a.unit = unit
    return a


def _stale_filter_text(a: StaleArgs) -> str:
    """Как бот понял аргументы /stale — чтобы опечатка была видна до карточек."""
    lines = ["• автор: " + ("<b>ещё в чате</b>" if a.online else "<b>вышел из чата</b>")]
    if a.lag_days:
        unit = "дн." if a.unit == "d" else "мес."
        warn = " ⚠️ в днях, не в месяцах" if a.unit == "d" else ""
        lines.append(f"• отставание от фронта: <b>≥ {a.lag_days if a.unit == 'd' else a.lag_days // MONTH_DAYS} {unit}</b>{warn}")
    else:
        lines.append("• отставание от фронта: любое")
    lines.append("• виза: " + ("<b>" + ", ".join(VISA_TYPES.get(v, v) for v in a.visas) + "</b>" if a.visas else "любая"))
    lines.append("• город: " + (f"<b>{a.city}</b>" if a.city else "любой"))
    return "\n".join(lines)


async def _send_stale_cards(message: Message, picked: list, online: bool) -> None:
    today = date.today()
    for r in sorted(picked, key=lambda x: (_d(x["queue_date"]) - _d(x["front"])).days)[:STALE_MAX_CARDS]:
        text, kb = _card(r, today, in_chat=online)
        try:
            await message.answer(text, reply_markup=kb)
        except TelegramRetryAfter as e:   # flood control — подождать и повторить один раз
            await asyncio.sleep(e.retry_after + 1)
            await message.answer(text, reply_markup=kb)
        await asyncio.sleep(0.3)
    if len(picked) > STALE_MAX_CARDS:
        await message.answer(f"Показаны первые {STALE_MAX_CARDS} из {len(picked)} — уточните фильтр (город, виза, срок).")


def _card(r, today: date, in_chat: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    q, f = _d(r["queue_date"]), _d(r["front"])
    when = fmt(r["queue_date"]) + (f" в {r['queue_time']}" if r["queue_time"] else "")
    text = (
        f"🏙 {r['city']} · {VISA_TYPES.get(r['visa_type'], r['visa_type'])}\n"
        f"👤 {user_label(r['username'], 'без ника')} (id {r['user_id']}) · анкета #{r['id']}\n"
        f"⏳ Постановка {when} · PLB {r['queue_num'] or '—'}\n"
        f"📍 Фронт {fmt(r['front'])} → отстал на <b>{(f - q).days} дн.</b> · ждёт {(today - q).days} дн.\n"
        + ("✅ Автор в чате" if in_chat else "❌ Автор вышел из чата")
    )
    rows = [[
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"stale:del:{r['id']}"),
        InlineKeyboardButton(text="✔️ Оставить", callback_data=f"stale:skip:{r['id']}"),
    ]]
    if r["message_id"]:
        rows.append([InlineKeyboardButton(text="👀 Пост анкеты", url=post_link(r["message_id"]))])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("stale"))
async def cmd_stale(message: Message, command: CommandObject) -> None:
    """/stale — позади фронта + автор вышел из чата (как раньше).
    /stale online [N] — позади фронта на ≥ N месяцев (по умолчанию 1) + автор ЕЩЁ В ЧАТЕ.
    /stale N — вышедшие, отставшие на ≥ N месяцев."""
    if not _is_admin(message.from_user.id):
        return
    a = _parse_stale_args(command.args)
    online = a.online
    rows = db.pending_behind_front()
    if a.lag_days:
        rows = [r for r in rows if (_d(r["front"]) - _d(r["queue_date"])).days >= a.lag_days]
    if a.visas:
        rows = [r for r in rows if r["visa_type"] in a.visas]
    if a.city:
        rows = [r for r in rows if r["city"] == a.city]
    who = "автор в чате" if online else "автор вышел из чата"
    lag_txt = a.lag_text
    if a.visas or a.city:
        lag_txt += " (" + ", ".join(filter(None, [a.city, "/".join(VISA_TYPES.get(v, v) for v in a.visas) if a.visas else None])) + ")"
    if not rows:
        await message.answer(f"Позади фронта{lag_txt} без письма никого нет.")
        return
    status = await message.answer(
        f"Позади фронта{lag_txt} без письма: <b>{len(rows)}</b>. Проверяю членство в чате…"
    )
    picked = []
    for r in rows:
        try:
            member = await message.bot.get_chat_member(CHAT_ID, r["user_id"])
            st = member.status
        except TelegramBadRequest:
            st = "unknown"
        is_left = st in ("left", "kicked")
        keep = (not is_left and st != "unknown") if online else is_left
        if keep:
            picked.append(r)
        await asyncio.sleep(0.1)
    if not picked:
        await status.edit_text(
            f"Позади фронта{lag_txt} {len(rows)} анкет, но с условием «{who}» — ни одной."
        )
        return
    _stale_pending[status.message_id] = {"ids": [r["id"] for r in picked], "online": online}
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"📋 Показать {len(picked)} карточек", callback_data=f"stale:show:{status.message_id}"),
        InlineKeyboardButton(text="✖️ Отмена", callback_data=f"stale:cancel:{status.message_id}"),
    ]])
    await status.edit_text(
        f"<b>/stale</b> — фильтр понят так:\n{_stale_filter_text(a)}\n\n"
        f"Позади фронта{lag_txt} без письма: <b>{len(rows)}</b>, из них {who}: <b>{len(picked)}</b>.\n"
        "Показать карточки с кнопками удаления?",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("stale:"))
async def stale_action(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer("Кнопка только для администратора.", show_alert=True)
        return
    _, action, rid = callback.data.split(":", 2)
    rid = int(rid)
    base = callback.message.html_text
    if action in ("show", "cancel"):
        pending = _stale_pending.pop(rid, None)
        if action == "cancel" or pending is None:
            note = "✖️ отменено" if pending is not None else "⌛ запрос устарел — повторите /stale"
            await callback.message.edit_text(base + f"\n\n{note}", reply_markup=None)
            await callback.answer()
            return
        wanted = set(pending["ids"])   # строки с полем front — только из pending_behind_front()
        rows = [row for row in db.pending_behind_front() if row["id"] in wanted]
        await callback.message.edit_text(base + f"\n\n📋 карточек: {len(rows)}, решение по каждой 👇", reply_markup=None)
        await callback.answer()
        await _send_stale_cards(callback.message, rows, pending["online"])
        return
    if action == "skip":
        await callback.message.edit_text(base + "\n\n<b>Решение:</b> ✔️ оставлена")
        await callback.answer()
        return
    row = db.get_report(rid)
    if row is None:
        await callback.message.edit_text(base + "\n\n<i>анкета уже удалена</i>")
        await callback.answer()
        return
    if row["letter_date"]:
        await callback.message.edit_text(base + "\n\n<b>⛔ У анкеты появилось письмо — не удаляю.</b>")
        await callback.answer()
        return
    how = await _delete_anketa(callback.bot, row, "stale")
    await callback.message.edit_text(base + f"\n\n<b>Решение:</b> 🗑 удалена ({how})")
    await callback.answer("Удалено")


async def _delete_anketa(bot, row, source: str) -> str:
    """Удаление анкеты админом: пост в теме (delete или заглушка, если старше 48 ч),
    запись в ленте приглашений, строка БД, кеш статистики. Возвращает, что стало с постом."""
    how = "поста не было"
    if row["message_id"]:
        try:
            await bot.delete_message(CHAT_ID, row["message_id"])
            how = "пост удалён"
        except TelegramBadRequest:
            try:  # старше 48 ч — Telegram не даёт удалить, ставим заглушку без кнопок
                await bot.edit_message_text(
                    chat_id=CHAT_ID, message_id=row["message_id"], text=TOMBSTONE,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
                )
                how = "пост заменён заглушкой"
            except TelegramBadRequest as e:
                how = f"пост не изменён ({e.message})"
    await _retire_invite(bot, row)
    db.delete_report(row["id"])
    stats.note_write(row["city"], row["visa_type"])
    log.info("admin /%s: удалена анкета %s (%s/%s), %s", source, row["id"], row["city"], row["visa_type"], how)
    return how


# ---------- /who: кто автор анкеты (в т.ч. анонимной) ----------

def _who_card(r) -> str:
    """Карточка анкеты для админа: реальный ник и id всегда, плюс как она подписана публично."""
    when = fmt(r["queue_date"]) + (f" в {r['queue_time']}" if r["queue_time"] else "")
    letter = fmt(r["letter_date"]) if r["letter_date"] else "ещё нет"
    flags = []
    if r["anon"]:
        flags.append("🙈 ник скрыт")
    if r["suspect"] and r["suspect_reason"] == "early":
        flags.append("ℹ️ вне очереди (до фронта не учитывается)")
    elif r["suspect"]:
        flags.append("⚠️ сомнительная: " + SUSPECT_LABELS.get(r["suspect_reason"] or "short", "иное"))
    created = r["created_at"][:10]
    lines = [
        f"<b>Анкета #{r['id']}</b> · {r['city']} · {VISA_TYPES.get(r['visa_type'], r['visa_type'])}",
        f"👤 Автор: <b>{user_label(r['username'], 'без ника')}</b> · id <code>{r['user_id']}</code>",
        f"🏷 Публичная подпись: {row_author(r)}" + (f" · {', '.join(flags)}" if flags else ""),
        f"⏳ Постановка {when} · PLB {r['queue_num'] or '—'} · 📬 письмо: {letter}",
        f"🗓 создана {created}" + (f", правка {r['updated_at'][:10]}" if r["updated_at"] else ""),
    ]
    if r["message_id"]:
        lines.append(f'<a href="{post_link(r["message_id"])}">👀 пост анкеты</a>')
    return "\n".join(lines)


SUSPECT_LABELS = {"jump": "мимо очереди", "short": "короткий срок", "admin": "иное (админ)",
                  "early": "вне очереди (без вины автора)"}


def _who_kb(r) -> InlineKeyboardMarkup:
    """Пометить сомнительной с причиной / снять пометку — в любой момент из карточки /who."""
    rid = r["id"]
    if r["suspect"]:
        label = "✅ Снять пометку «вне очереди»" if r["suspect_reason"] == "early" else "✅ Снять пометку «сомнительная»"
        rows = [[InlineKeyboardButton(text=label, callback_data=f"whos:{rid}:clear")]]
    else:
        rows = [
            [InlineKeyboardButton(text="ℹ️ Вне очереди (без вины автора)", callback_data=f"whos:{rid}:early")],
            [InlineKeyboardButton(text="⚠️ Сомнительная: мимо очереди", callback_data=f"whos:{rid}:jump")],
            [InlineKeyboardButton(text="⚠️ Сомнительная: короткий срок", callback_data=f"whos:{rid}:short")],
            [InlineKeyboardButton(text="⚠️ Сомнительная: иное", callback_data=f"whos:{rid}:admin")],
        ]
    rows.append([InlineKeyboardButton(text="🗑 Удалить анкету", callback_data=f"whodel:{rid}:ask")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("whodel:"))
async def who_delete(callback: CallbackQuery) -> None:
    """Удаление из карточки /who: сначала подтверждение, затем тот же флоу, что в /stale."""
    if not _is_admin(callback.from_user.id):
        await callback.answer("Кнопка только для администратора.", show_alert=True)
        return
    _, rid, step = callback.data.split(":", 2)
    rid = int(rid)
    row = db.get_report(rid)
    if row is None:
        await callback.message.edit_text(_strip_tail(callback.message.html_text) + "\n\n<i>анкета уже удалена</i>")
        await callback.answer()
        return
    card = _who_card(row)
    if step == "ask":
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Да, удалить безвозвратно", callback_data=f"whodel:{rid}:yes")],
            [InlineKeyboardButton(text="↩️ Отмена", callback_data=f"whodel:{rid}:no")],
        ])
        letter = " У анкеты есть письмо — оно уйдёт из статистики." if row["letter_date"] else ""
        await callback.message.edit_text(
            card + f"\n\n<b>Удалить анкету #{rid}?</b> Пост в теме и запись в ленте тоже будут убраны.{letter}",
            reply_markup=kb, disable_web_page_preview=True,
        )
    elif step == "no":
        await callback.message.edit_text(card, reply_markup=_who_kb(row), disable_web_page_preview=True)
    else:
        how = await _delete_anketa(callback.bot, row, "who")
        await callback.message.edit_text(card + f"\n\n<b>🗑 Удалена</b> · {how}", disable_web_page_preview=True)
    await callback.answer()


def _strip_tail(html: str) -> str:
    """Карточка без приписок-решений (всё после пустой строки-разделителя)."""
    return html.split("\n\n")[0]


async def _redraw_public(bot, row) -> str:
    """Перерисовать пост анкеты в теме и запись в ленте приглашений по текущей строке БД."""
    how = "поста нет"
    if row["message_id"]:
        text, city, visa = build_post_text_from_row(row)
        me = await bot.me()
        try:
            await bot.edit_message_text(chat_id=CHAT_ID, message_id=row["message_id"], text=text,
                                        reply_markup=post_kb(me.username, city, visa))
            how = "пост обновлён"
        except TelegramBadRequest as e:
            how = "пост без изменений" if "not modified" in e.message else f"пост не изменён ({e.message})"
    if row["invite_msg_id"] and row["letter_date"]:
        await _update_invite(bot, row["invite_msg_id"], row_to_data(row), row["username"], "без ника",
                             row["message_id"])
        how += ", лента обновлена"
    return how


@router.callback_query(F.data.startswith("whos:"))
async def who_suspect(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer("Кнопка только для администратора.", show_alert=True)
        return
    _, rid, action = callback.data.split(":", 2)
    rid = int(rid)
    row = db.get_report(rid)
    if row is None:
        await callback.message.edit_text(callback.message.html_text + "\n\n<i>анкета уже удалена</i>")
        await callback.answer()
        return
    if action == "clear":
        db.set_suspect(rid, 0)
        verdict = "✅ пометка снята"
    elif action == "early":
        if not row["letter_date"]:
            await callback.answer("«Вне очереди» — только для анкет с полученным письмом.", show_alert=True)
            return
        db.set_suspect(rid, 1, action)
        verdict = "ℹ️ помечена: вне очереди — вернётся в статистику, когда фронт дойдёт до неё"
    else:
        db.set_suspect(rid, 1, action)
        verdict = f"⚠️ помечена: {SUSPECT_LABELS.get(action, action)}"
    row = db.get_report(rid)
    how = await _redraw_public(callback.bot, row)
    stats.note_write(row["city"], row["visa_type"])
    log.info("admin /who: анкета %s — %s (%s)", rid, verdict, how)
    await callback.message.edit_text(_who_card(row) + f"\n\n<b>{verdict}</b> · {how}",
                                     reply_markup=_who_kb(row), disable_web_page_preview=True)
    await callback.answer("Готово")


def _resolve_user(arg: str) -> int | None:
    """user_id по числу или по @нику (ник — через анкеты пользователя)."""
    if arg.lstrip("-").isdigit():
        return int(arg)
    rows = db.reports_by_username(arg)
    return rows[0]["user_id"] if rows else None


@router.message(Command("ban"))
async def cmd_ban(message: Message, command: CommandObject) -> None:
    """Админ: /ban <id|@nick> [причина] — в чёрный список бота и бан в группе; /ban — список."""
    if not _is_admin(message.from_user.id):
        return
    parts = (command.args or "").split(maxsplit=1)
    if not parts:
        rows = db.banned_all()
        if not rows:
            await message.answer("Чёрный список пуст. Использование: <code>/ban 123456 причина</code> или <code>/ban @nick</code>")
            return
        activity.flush()
        lines = []
        for r in rows:
            n, last = activity.banned_attempts(r["user_id"], r["created_at"])
            knock = f" · после бана {n} попыток, последняя {activity.fmt_local_dt(last)}" if n else " · после бана тишина"
            lines.append(f"• <code>{r['user_id']}</code> — {r['reason'] or 'без причины'} ({r['created_at'][:10]}){knock}")
        await message.answer("🚫 <b>Чёрный список</b> (" + str(len(rows)) + "):\n" + "\n".join(lines))
        return
    uid = _resolve_user(parts[0])
    if uid is None:
        await message.answer(f"Не нашёл пользователя {parts[0]}: по нику ищу только среди авторов анкет, укажите id.")
        return
    if uid in admin_ids():
        await message.answer("Админа банить не буду.")
        return
    reason = parts[1].strip() if len(parts) > 1 else None
    group = await _ban_everywhere(message.bot, uid, reason)
    await message.answer(f"🚫 <code>{uid}</code> в чёрном списке бота, {group}.")


async def _ban_everywhere(bot, uid: int, reason: str | None) -> str:
    ban.ban(uid, reason)
    db.notify_delete(uid)
    try:
        await bot.ban_chat_member(CHAT_ID, uid)
        return "в группе забанен"
    except TelegramBadRequest as e:
        return f"в группе не забанен: {e}"


@router.message(Command("scan"))
async def cmd_scan(message: Message, command: CommandObject) -> None:
    """Админ: /scan — сканеры за вчера; /scan сегодня; /scan 2026-12-04."""
    if not _is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip().lower()
    if arg in ("сегодня", "today"):
        day = date.today()
    elif arg:
        try:
            day = _d(arg)
        except ValueError:
            await message.answer("Использование: <code>/scan</code> (вчера), <code>/scan сегодня</code>, <code>/scan 2026-12-04</code>")
            return
    else:
        day = date.today() - timedelta(days=1)
    activity.flush()
    n = await activity.send_scan_report(message.bot, day, message.chat.id, CHAT_ID, admin_ids())
    if not n:
        await message.answer(f"За {day:%d.%m} подозрительной активности нет.")


@router.callback_query(F.data.startswith("scan:"))
async def scan_decision(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, action, uid = callback.data.split(":")
    uid = int(uid)
    if action == "ban":
        group = await _ban_everywhere(callback.bot, uid, f"сканер: отчёт /scan {date.today():%d.%m}")
        tail = f"🚫 Забанен, {group}."
    else:
        tail = "✅ Пропущено."
    try:
        await callback.message.edit_text(callback.message.html_text + "\n\n" + tail)
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.message(Command("unban"))
async def cmd_unban(message: Message, command: CommandObject) -> None:
    """Админ: /unban <id|@nick> — убрать из чёрного списка и снять бан в группе."""
    if not _is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip()
    uid = _resolve_user(arg) if arg else None
    if uid is None:
        await message.answer("Использование: <code>/unban 123456</code> или <code>/unban @nick</code>")
        return
    ban.unban(uid)
    try:
        await message.bot.unban_chat_member(CHAT_ID, uid, only_if_banned=True)
        group = "бан в группе снят"
    except TelegramBadRequest as e:
        group = f"в группе: {e}"
    await message.answer(f"✅ <code>{uid}</code> убран из чёрного списка, {group}.")


@router.message(Command("who"))
async def cmd_who(message: Message, command: CommandObject) -> None:
    """Админ: /who 1497 — автор анкеты по номеру; /who @nick — все анкеты пользователя;
    /who 1229221773 — все анкеты по user_id (число ≥ 1 000 000 считается user_id, не номером анкеты)."""
    if not _is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip()
    if not arg:
        await message.answer("Использование: <code>/who 1497</code> (номер анкеты), <code>/who @nick</code> "
                             "или <code>/who 1229221773</code> (user_id)")
        return
    if arg.isdigit() and int(arg) >= WHO_USER_ID_MIN:
        rows = db.reports_by_user(int(arg))
        if not rows:
            await message.answer(f"У пользователя <code>{arg}</code> анкет нет.")
            return
        await message.answer(f"Анкеты пользователя <code>{arg}</code>: <b>{len(rows)}</b>")
    elif arg.lstrip("#").isdigit():
        row = db.get_report(int(arg.lstrip("#")))
        if row is None:
            await message.answer(f"Анкеты #{arg.lstrip('#')} нет (удалена?).")
            return
        rows = [row]
    else:
        rows = db.reports_by_username(arg)
        if not rows:
            await message.answer(f"Анкет с ником {arg} не нашёл. Ник хранится на момент последней правки анкеты.")
            return
    for r in rows[:10]:
        await message.answer(_who_card(r), reply_markup=_who_kb(r), disable_web_page_preview=True)
    if len(rows) > 10:
        await message.answer(f"…и ещё {len(rows) - 10}.")
