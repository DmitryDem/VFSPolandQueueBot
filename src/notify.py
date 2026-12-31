"""Напоминания о приближении очереди (бета): команда /notify и вечерняя задача.

Отдельная функция, не часть анкеты. Подписаться могут только участники группы (CHAT_ID)
с анкетой без отмеченного письма. Кому слать — решается по истории раздач (симуляция 2026-12-06:
точность среди тех, кто отмечает письма, 55–90% по округам, полнота 65–74%), поэтому:
  • «заблаговременное» — один раз, когда согласованный прогноз впервые попадает в две ближайшие раздачи;
  • «накануне раздачи» — вечером перед днём волны, если прогноз попадает в ±3 дня от раздачи или
    разрыв до фронта меньше типичного шага фронта за одну раздачу; не больше EVE_MAX_EMPTY пустых;
  • «фронт прошёл вашу дату» — один раз вечером дня раздачи, если письмо так и не отмечено.
Расчёт идёт в отдельном потоке по заранее построенным индексам пар город×виза (stats.PairIndex),
чтобы не блокировать бота; перед отправкой членство в группе перепроверяется.
"""
from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from src import db, stats
from src.report_flow import CHAT_ID, VISA_TYPES

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == "private")  # команда работает только в личке, в группе молчим

NOTIFY_HOUR = 19          # локальное время вечерней задачи
EVE_WINDOW_DAYS = 3       # прогноз в ±N дней от раздачи — «в зоне раздачи»
EVE_MAX_EMPTY = 2         # после стольких пустых «накануне» больше не шлём
GROUP_URL = "https://t.me/vfspolandstats"

_WD_ACC = ["в понедельник", "во вторник", "в среду", "в четверг", "в пятницу", "в субботу", "в воскресенье"]
_WD_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


async def in_group(bot: Bot, user_id: int) -> bool:
    """Участник группы: та же логика, что в ежедневной проверке членства (main.membership_refresh_loop)."""
    try:
        m = await bot.get_chat_member(CHAT_ID, user_id)
    except Exception as e:
        log.warning("get_chat_member(group) user=%s: %s", user_id, e)
        return False
    if m.status in ("left", "kicked"):
        return False
    return not (m.status == "restricted" and getattr(m, "is_member", True) is False)


def pending_reports(user_id: int) -> list:
    return [r for r in db.reports_by_user(user_id) if not r["letter_date"] and not r["suspect"]]


def _fmt(d: date) -> str:
    return d.strftime("%d.%m.%Y")


# ---------- команда ----------

@router.message(CommandStart(deep_link=True, magic=F.args == "notify"))
async def notify_deeplink(message: Message, bot: Bot) -> None:
    """Ссылка «напомнить» из постов группы: то же, что /notify."""
    await cmd_notify(message, bot)


@router.message(Command("notify"))
async def cmd_notify(message: Message, bot: Bot) -> None:
    uid = message.from_user.id
    if db.notify_get(uid):
        db.notify_delete(uid)
        await message.answer("🔕 Напоминания выключены. Включить снова — /notify.")
        return
    if not pending_reports(uid):
        await message.answer(
            "Напоминания работают по вашей анкете, пока письмо не отмечено.\n"
            "Сначала заполните анкету — /report, затем снова отправьте /notify."
        )
        return
    if not await in_group(bot, uid):
        await message.answer(
            f'🔔 Напоминания доступны участникам нашей <a href="{GROUP_URL}">группы</a>.\n'
            "Вступите в группу и снова выберите «Напомнить, когда очередь подойдёт» в меню бота.",
            disable_web_page_preview=True,
        )
        return
    db.notify_set(uid, created_at=db._now())
    db.log_event(uid, "notify_on")
    await message.answer(
        "🔔 <b>Напоминания включены</b> (функция экспериментальная).\n\n"
        "Что будет приходить, вечером и только по вашей анкете:\n"
        "• один раз — когда ваша очередь по прогнозу попадает в две ближайшие раздачи приглашений;\n"
        "• накануне раздачи — если по нашим данным вы в её зоне (не больше двух раз, если письмо не пришло);\n"
        "• один раз — когда приглашения дошли до вашей даты постановки, а письмо в анкете не отмечено.\n\n"
        "Это оценка по анкетам участников, не данные VFS: примерно одно напоминание из двух-трёх "
        "окажется ранним, а в городах с «рваной» очередью — чаще. Когда письмо придёт, отметьте его в "
        "анкете (/report) — напоминания остановятся сами.\n\n"
        "Выключить — /notify."
    )


# ---------- вечерняя задача ----------

@dataclass
class PlanItem:
    user_id: int
    kind: str                       # advance | eve | passed
    text: str
    updates: dict = field(default_factory=dict)


def _label(city: str, visa: str) -> str:
    return f"{city} — {VISA_TYPES.get(visa, visa)}"


def _when(r) -> str:
    return _fmt(date.fromisoformat(r["queue_date"])) + (f" в {r['queue_time']}" if r["queue_time"] else "")


def build_plan(today: date) -> tuple[list[PlanItem], dict[int, dict], list[int]]:
    """Решает, кому и что слать сегодня вечером. Синхронно, для запуска в потоке.
    Возвращает (сообщения, обновления счётчиков без сообщения, подписчики без ожидающих анкет —
    письмо отмечено или анкета удалена; их подписку снимаем)."""
    subs = db.notify_all()
    if not subs:
        return [], {}, []
    tomorrow = today + timedelta(days=1)
    rows = db.reports_for_survival_times()
    indexes: dict[tuple[str, str], stats.PairIndex] = {}
    km_cache: dict[tuple[str, str], int | None] = {}

    def index_for(city: str, visa: str) -> stats.PairIndex:
        key = (city, visa)
        if key not in indexes:
            indexes[key] = stats.build_pair_index(city, visa, today, rows)
            km_cache[key] = stats.km_forecast_wait(city, visa, today)
        return indexes[key]

    plan: list[PlanItem] = []
    silent: dict[int, dict] = {}
    done: list[int] = []
    for sub in subs:
        uid = sub["user_id"]
        pend = pending_reports(uid)
        if not pend:
            done.append(uid)
            continue
        upd: dict = {}
        primary = pend[0]["id"]
        if sub["report_id"] != primary:  # сменилась анкета — счётчики заново
            upd.update(report_id=primary, advance_sent=0, eve_sent=0, eve_empty=0, passed_sent=0, last_wave=None)
            sub = dict(sub, **upd)
        texts: list[tuple[str, str]] = []   # (kind, text)
        for r in pend:
            city, visa = r["city"], r["visa_type"]
            qd = date.fromisoformat(r["queue_date"])
            qt = r["queue_time"]
            idx = index_for(city, visa)
            ff = stats.front_forecast(city, visa, qd, qt, today, rows=rows)
            c = stats.combined_forecast(city, visa, qd, qt, today, ff, index=idx, km=km_cache[(city, visa)])
            nxt = stats.next_wave_date(city, tomorrow)
            if nxt is None or idx.front is None:
                continue
            is_eve = nxt == tomorrow
            was_wave_today = stats.next_wave_date(city, today) == today
            label, when = _label(city, visa), _when(r)
            # раздача была сегодня, «накануне» слали на неё, письма нет — пустое
            if was_wave_today and sub["last_wave"] == today.isoformat() and "eve_counted" not in upd:
                upd["eve_empty"] = int(sub["eve_empty"]) + 1
                upd["eve_counted"] = True
            if was_wave_today and c.passed and not int(sub["passed_sent"]):
                texts.append(("passed",
                    f"📬 <b>Приглашения дошли до вашей даты постановки</b>\n"
                    f"{label}: по анкетам участников письма получили вставшие до "
                    f"<b>{stats._fmt_front(idx.front, 0.0)}</b>, ваша постановка — {when}.\n"
                    "Проверьте почту и папку «Спам». Письмо пришло — отметьте его: /report. "
                    "Если нет — подождите следующую раздачу: иногда письма приходят не по порядку.\n"
                    "<i>Больше напоминаний по этой анкете не будет.</i>"))
                upd["passed_sent"] = 1
                continue
            if c.passed:
                continue
            if is_eve and sub["last_wave"] != tomorrow.isoformat() and int(sub["eve_empty"]) < EVE_MAX_EMPTY:
                rule_a = c.main is not None and abs((c.main - tomorrow).days) <= EVE_WINDOW_DAYS
                step = stats.wave_step(city, idx, today)
                user_dt = stats._queue_dt(qd, qt, default_h=12)
                gap = (user_dt - idx.front).total_seconds() / 86400
                rule_b = step is not None and gap <= step
                if rule_a or rule_b:
                    wd = tomorrow.weekday()
                    texts.append(("eve",
                        f"🔔 <b>Завтра, {_WD_SHORT[wd]} {tomorrow:%d.%m}, ожидается раздача приглашений</b>\n"
                        f"{label}, постановка {when}: по нашим данным вы в зоне этой раздачи. "
                        f"Проверьте почту и папку «Спам» {_WD_ACC[wd]} вечером.\n"
                        "Письмо придёт — отметьте его в анкете: /report. Подробный прогноз — /my.\n"
                        "<i>Оценка по анкетам участников, может оказаться ранней.</i>"))
                    upd["last_wave"] = tomorrow.isoformat()
                    upd["eve_sent"] = int(sub["eve_sent"]) + 1
                    continue
            if not int(sub["advance_sent"]) and c.main is not None:
                nxt2 = stats.next_wave_date(city, nxt + timedelta(days=1))
                if nxt2 and c.main <= nxt2:
                    texts.append(("advance",
                        f"🔔 <b>Ваша очередь приближается</b>\n"
                        f"{label}, постановка {when}: по нашему прогнозу письмо может прийти в одну из двух "
                        f"ближайших раздач — <b>{_fmt(nxt)}</b> или <b>{_fmt(nxt2)}</b>. Накануне напомним ещё раз.\n"
                        "Подробный прогноз — /my."))
                    upd["advance_sent"] = 1
        upd.pop("eve_counted", None)
        if texts:
            kinds = {k for k, _ in texts}
            kind = "passed" if "passed" in kinds else ("eve" if "eve" in kinds else "advance")
            upd["last_sent"] = db._now()
            plan.append(PlanItem(uid, kind, "\n\n".join(t for _, t in texts), upd))
        elif upd:
            silent[uid] = upd
    return plan, silent, done


DONE_TEXT = ("🔕 Напоминания выключены: по вашим анкетам письмо уже отмечено, ожидающих анкет не осталось. "
             "Спасибо, что отметили результат — это помогает прогнозам остальных.\n"
             "Если встанете в очередь снова — заполните анкету (/report) и включите напоминания в меню бота.")


async def run_once(bot: Bot, today: date | None = None) -> None:
    today = today or date.today()
    plan, silent, done = await asyncio.to_thread(build_plan, today)
    for uid, upd in silent.items():
        db.notify_set(uid, **upd)
    finished = 0
    for uid in done:   # письмо отмечено (или анкета удалена), ждать больше нечего — снимаем подписку
        db.notify_delete(uid)
        db.log_event(uid, "notify_done")
        finished += 1
        try:
            await bot.send_message(uid, DONE_TEXT)
        except Exception:
            pass
        await asyncio.sleep(0.1)
    sent = dropped = 0
    for item in plan:
        if not await in_group(bot, item.user_id):
            db.notify_delete(item.user_id)
            dropped += 1
            try:
                await bot.send_message(item.user_id, "🔕 Напоминания отключены: вы вышли из группы. "
                                                     "Вернитесь в группу и включите их снова в меню бота.")
            except Exception:
                pass
            continue
        try:
            await bot.send_message(item.user_id, item.text, disable_web_page_preview=True)
            db.notify_set(item.user_id, **item.updates)
            sent += 1
        except TelegramForbiddenError:
            db.notify_delete(item.user_id)   # бот заблокирован
            dropped += 1
        except Exception:
            log.exception("напоминание user=%s не отправлено", item.user_id)
        await asyncio.sleep(0.1)
    log.info("Напоминания: подписчиков %d, отправлено %d, отписано %d, завершено (письмо получено) %d",
             len(db.notify_all()) + dropped + finished, sent, dropped, finished)


async def notify_loop(bot: Bot) -> None:
    while True:
        now = datetime.now()
        target = now.replace(hour=NOTIFY_HOUR, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            await run_once(bot)
        except Exception:
            log.exception("Ошибка вечерней задачи напоминаний")
