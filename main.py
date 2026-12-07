"""Точка входа: Telegram-бот сбора статистики очереди на польскую визу."""
import asyncio
import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat, ErrorEvent, FSInputFile,
    InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto,
)
from dotenv import load_dotenv

from src import cards, db, stats
from src.activity import ActionMiddleware, activity_loop
from src.ban import BanMiddleware
from src.admin_flow import _redraw_public
from src.admin_flow import router as admin_router
from src.browse_flow import router as browse_router
from src.captcha import router as captcha_router
from src.docs_flow import router as docs_router
from src.notify import notify_loop
from src.notify import router as notify_router
from src.report_flow import CHAT_ID, CITIES, TOPICS, VISA_TYPES, admin_ids, router
from src.stats_flow import router as stats_router
from src.topic_logger import router as topic_router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("matplotlib").setLevel(logging.WARNING)  # не спамить info при построении графиков
log = logging.getLogger("main")

DAILY_SUMMARY_HOUR = 9  # локальное время ежедневной сводки
WAVE_REPORT_HOUR = 21   # отчёт о прошедшей раздаче (картинка по округу), если раздача была

# Ссылка на группу — для кнопки под постами канала (канал ведёт в группу)
GROUP_URL = "https://t.me/vfspolandstats"


TELEGRAM_MSG_LIMIT = 4096


def _split_message(text: str, limit: int = 3900) -> list[str]:
    """Режет длинный текст на части по границам строк (лимит Telegram — 4096)."""
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for line in text.split("\n"):
        # одна строка длиннее лимита — жёстко режем по символам (крайне маловероятно)
        while len(line) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


def _channel_id() -> int | str | None:
    """Публичный канал для дублирования сводки (опционально). ID (int) или @username."""
    v = os.environ.get("CHANNEL_ID")
    if not v:
        return None
    return int(v) if v.lstrip("-").isdigit() else v


async def daily_summary_loop(bot: Bot) -> None:
    stats_topic = TOPICS["service_topics"].get("stats")
    if not stats_topic:
        log.warning("Тема «Статистика» не настроена — автосводка выключена")
        return
    channel_id = _channel_id()
    while True:
        now = datetime.now()
        target = now.replace(hour=DAILY_SUMMARY_HOUR, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            await release_early_marks(bot)
        except Exception:
            log.exception("Ошибка автоснятия пометок «вне очереди»")
        try:
            text = stats.build_daily_summary(CITIES, VISA_TYPES, with_rows=False)
            if not text:
                log.info("Ежедневная сводка пропущена: данных нет")
                continue
            # карточки по округам с водяным знаком (цифры по городам) + рейтинги городов
            card_paths = cards.render_district_cards(CITIES, VISA_TYPES)
            paths = card_paths + _render_ranking_charts()
            channel_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="💬 Обсуждение и анкета — в группе", url=GROUP_URL)
            ]])
            general_topic = TOPICS["service_topics"].get("general")
            try:
                await _publish_summary(bot, text, paths, CHAT_ID, stats_topic)
                if channel_id:
                    await _publish_summary(bot, text, paths, channel_id, None, reply_markup=channel_kb)
                if general_topic and card_paths:
                    # дубль карточек в тему общения: там сводку читают чаще всего
                    await _publish_cards(bot, card_paths, CHAT_ID, general_topic,
                                         _cards_caption(stats_topic))
            finally:
                for p in paths:
                    Path(p).unlink(missing_ok=True)
            log.info("Ежедневная сводка опубликована%s%s",
                     " (+канал)" if channel_id else "", " (+чат)" if general_topic else "")
        except Exception:
            log.exception("Ошибка публикации ежедневной сводки")


def _wave_caption(wave: date, title: str, n: int, updated: bool) -> str:
    tail = " (уточнено на следующий день)" if updated else ""
    return (f"📬 <b>Раздача {wave:%d.%m} — {title}</b>: по анкетам участников за день {n} писем{tail}. "
            f"Подробнее — {stats.deep_link('stats', 'статистика')}, "
            f"{stats.deep_link('my', 'прогноз по своей дате')} {stats.BOT_TAG}")


async def _refresh_wave_posts(bot: Bot, wave: date) -> int:
    """Перерисовывает вчерашние карточки раздачи по дополненным анкетам и заменяет посты на месте."""
    posts = db.wave_posts(wave.isoformat())
    if not posts:
        return 0
    items = await asyncio.to_thread(cards.render_wave_cards, CITIES, VISA_TYPES, wave)
    by_title = {title: (path, n) for path, title, n in items}
    done = 0
    try:
        for p in posts:
            hit = by_title.get(p["district"])
            if not hit:
                continue
            path, n = hit
            media = InputMediaPhoto(media=FSInputFile(path), caption=_wave_caption(wave, p["district"], n, True))
            chat_id = int(p["chat_id"]) if p["chat_id"].lstrip("-").isdigit() else p["chat_id"]
            try:
                await bot.edit_message_media(chat_id=chat_id, message_id=p["message_id"], media=media)
                done += 1
            except TelegramBadRequest as e:
                if "not modified" not in str(e):
                    log.warning("правка поста раздачи %s/%s: %s", chat_id, p["message_id"], e)
            await asyncio.sleep(0.3)
    finally:
        for path, _, _ in items:
            Path(path).unlink(missing_ok=True)
        db.wave_posts_delete(wave.isoformat())
    return done


async def wave_report_loop(bot: Bot) -> None:
    """Вечером дня раздачи (по расписанию округа) — карточка «что принесла раздача» в тему
    «Статистика», канал и чат. Если писем за день меньше cards.WAVE_MIN_LETTERS — молчим.
    На следующий день в то же время вчерашние карточки перерисовываются по дополненным анкетам."""
    stats_topic = TOPICS["service_topics"].get("stats")
    general_topic = TOPICS["service_topics"].get("general")
    channel_id = _channel_id()
    while True:
        now = datetime.now()
        target = now.replace(hour=WAVE_REPORT_HOUR, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        today = date.today()
        try:
            refreshed = await _refresh_wave_posts(bot, today - timedelta(days=1))
            if refreshed:
                log.info("Отчёт о раздаче за вчера уточнён: постов %d", refreshed)
        except Exception:
            log.exception("Ошибка уточнения отчёта о раздаче")
        try:
            items = await asyncio.to_thread(cards.render_wave_cards, CITIES, VISA_TYPES)
            for path, title, n in items:
                caption = _wave_caption(today, title, n, False)
                targets = []
                if stats_topic:
                    targets.append((CHAT_ID, stats_topic))
                if channel_id:
                    targets.append((channel_id, None))
                if general_topic:
                    targets.append((CHAT_ID, general_topic))
                try:
                    for chat_id, thread in targets:
                        msg = await bot.send_photo(chat_id, FSInputFile(path), message_thread_id=thread, caption=caption)
                        db.wave_post_add(today.isoformat(), title, chat_id, msg.message_id)
                finally:
                    Path(path).unlink(missing_ok=True)
            log.info("Отчёт о раздаче: округов %d", len(items))
        except Exception:
            log.exception("Ошибка отчёта о раздаче")


async def release_early_marks(bot: Bot) -> None:
    """Снимает пометку «вне очереди» с анкет, до которых фронт очереди уже дошёл:
    они снова учитываются в статистике, пост и лента перерисовываются."""
    rows = db.early_caught_up()
    if not rows:
        return
    lines = []
    for r in rows:
        db.set_suspect(r["id"], 0)
        row = db.get_report(r["id"])
        how = await _redraw_public(bot, row)
        stats.invalidate(row["city"], row["visa_type"])
        log.info("«вне очереди» снята: анкета %s (%s %s, постановка %s, фронт %s) — %s",
                 r["id"], r["city"], r["visa_type"], r["queue_date"], r["front"], how)
        lines.append(f"#{r['id']} · {r['city']} · {VISA_TYPES.get(r['visa_type'], r['visa_type'])} · "
                     f"постановка {r['queue_date']} · ждущих раньше нет (хвост {r['front'] or '—'})")
    admin = os.environ.get("ADMIN_CHAT_ID")
    if admin:
        try:
            await bot.send_message(int(admin), "ℹ️ <b>Фронт дошёл — пометка «вне очереди» снята:</b>\n"
                                   + "\n".join(lines))
        except TelegramBadRequest:
            log.warning("Не удалось уведомить админа об автоснятии пометок")


async def membership_refresh_loop(bot: Bot) -> None:
    """Раз в сутки (08:30) обновляет членство ожидающих: ушедшие исключаются из KM-оценки."""
    from src import db

    while True:
        now = datetime.now()
        target = now.replace(hour=8, minute=30, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            uids = db.waiting_user_ids()
            checked = left = 0
            for uid in uids:
                try:
                    m = await bot.get_chat_member(CHAT_ID, uid)
                    st = m.status
                    in_group = st not in ("left", "kicked") and not (
                        st == "restricted" and getattr(m, "is_member", True) is False
                    )
                    db.set_membership(uid, in_group)
                    checked += 1
                    if not in_group:
                        left += 1
                except Exception:
                    pass
                await asyncio.sleep(0.12)
            log.info("Членство обновлено: проверено %d, ушедших %d", checked, left)
        except Exception:
            log.exception("Ошибка обновления членства")


def _render_ranking_charts() -> list[str]:
    """По типам виз: города × (по получившим vs с учётом ожидающих, KM)."""
    return stats.render_wait_by_city_charts(CITIES, VISA_TYPES)


def _cards_caption(stats_topic: int) -> str:
    stats_link = f"https://t.me/c/{str(CHAT_ID).removeprefix('-100')}/{stats_topic}"
    return (
        f"📊 <b>Очередь VFS на {datetime.now():%d.%m.%Y} — по округам</b>\n"
        f"Подробности и графики — в теме <a href=\"{stats_link}\">«Статистика»</a>, "
        f"{stats.deep_link('my', 'личный прогноз по своей дате')} — в личке с ботом {stats.BOT_TAG}"
    )


async def _publish_cards(bot: Bot, card_paths: list[str], chat_id: int | str,
                         thread_id: int | None, caption: str) -> None:
    """Карточки округов одной медиагруппой с подписью на первой (без текста сводки)."""
    media = [InputMediaPhoto(media=FSInputFile(p), caption=caption if i == 0 else None)
             for i, p in enumerate(card_paths[:10])]
    if len(media) == 1:
        await bot.send_photo(chat_id=chat_id, message_thread_id=thread_id,
                             photo=media[0].media, caption=caption)
    else:
        await bot.send_media_group(chat_id=chat_id, message_thread_id=thread_id, media=media)


async def _publish_summary(bot: Bot, text: str, chart_paths: list[str],
                           chat_id: int | str, thread_id: int | None,
                           reply_markup: InlineKeyboardMarkup | None = None) -> None:
    """Публикует текст сводки (с разбивкой) и графики в один адресат (тему или канал).

    reply_markup (если задан) отправляется отдельным финальным сообщением ПОСЛЕ
    графиков — так кнопка-ссылка в группу оказывается в самом низу поста (медиа-группа
    свои кнопки нести не может).
    """
    for chunk in _split_message(text):
        await bot.send_message(chat_id=chat_id, message_thread_id=thread_id, text=chunk)
    for i in range(0, len(chart_paths), 10):  # медиагруппа — не больше 10 фото
        chunk = chart_paths[i:i + 10]
        if len(chunk) == 1:
            await bot.send_photo(chat_id=chat_id, message_thread_id=thread_id,
                                 photo=FSInputFile(chunk[0]))
        else:
            media = [InputMediaPhoto(media=FSInputFile(p)) for p in chunk]
            await bot.send_media_group(chat_id=chat_id, message_thread_id=thread_id, media=media)
    if reply_markup:
        await bot.send_message(
            chat_id=chat_id, message_thread_id=thread_id,
            text="💬 Вопросы, обсуждение и заполнение анкеты — в нашей группе 👇",
            reply_markup=reply_markup, disable_web_page_preview=True,
        )


# безобидные ошибки Telegram: гасим тихо, чтобы не засорять лог и не рвать обработчик
_BENIGN = ("message is not modified", "query is too old", "message to edit not found",
           "message can't be edited")


async def on_error(event: ErrorEvent) -> bool:
    exc = event.exception
    if isinstance(exc, TelegramBadRequest) and any(s in str(exc) for s in _BENIGN):
        log.debug("benign Telegram error ignored: %s", exc)
        return True  # обработано — не логируем как ERROR
    log.exception("Unhandled update error", exc_info=exc)
    return True


async def main() -> None:
    load_dotenv()
    bot = Bot(
        token=os.environ["BOT_TOKEN"],
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.errors.register(on_error)
    dp.update.outer_middleware(ActionMiddleware())  # журнал действий (src/activity.py), в т.ч. попытки забаненных
    dp.update.outer_middleware(BanMiddleware())  # забаненные (src/ban.py) не доходят до роутеров
    dp.include_router(captcha_router)
    dp.include_router(admin_router)
    dp.include_router(docs_router)
    dp.include_router(browse_router)
    dp.include_router(stats_router)
    dp.include_router(notify_router)
    dp.include_router(router)
    dp.include_router(topic_router)
    commands = [
        BotCommand(command="report", description="Заполнить/дополнить анкету"),
        BotCommand(command="mine", description="Моя анкета"),
        BotCommand(command="queue", description="Очередь города по порядку постановки"),
        BotCommand(command="stats", description="Статистика и прогноз очереди"),
        BotCommand(command="my", description="Персональный прогноз по вашей дате"),
        BotCommand(command="near", description="Люди рядом в очереди"),
        BotCommand(command="notify", description="Напомнить, когда очередь подойдёт (бета)"),
        BotCommand(command="wait", description="Сроки ожидания приглашения (графики)"),
        BotCommand(command="terms", description="На какой срок выдают визы"),
        BotCommand(command="docs", description="Документы, сборы, порядок подачи"),
        BotCommand(command="cancel", description="Отменить текущую анкету"),
    ]
    await bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
    from src.report_flow import admin_ids
    admin_cmds = commands + [
        BotCommand(command="stale", description="Админ: анкеты позади фронта (online [2 | 2д] [C|D_WORK] [город])"),
        BotCommand(command="who", description="Админ: анкета по номеру или нику — автор, пометка «сомнительная»"),
    ]
    for aid in admin_ids():  # админские команды видны только в личках администраторов
        try:
            await bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=aid))
        except TelegramBadRequest as e:  # админ ещё не открывал личку с ботом
            log.warning("не удалось задать админ-команды для %s: %s", aid, e)
    await bot.delete_webhook(drop_pending_updates=False)
    asyncio.create_task(daily_summary_loop(bot))
    asyncio.create_task(membership_refresh_loop(bot))
    asyncio.create_task(notify_loop(bot))
    asyncio.create_task(wave_report_loop(bot))
    asyncio.create_task(activity_loop(bot, CHAT_ID, admin_ids()))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
