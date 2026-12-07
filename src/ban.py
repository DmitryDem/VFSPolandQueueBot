"""Чёрный список бота: забаненные user_id игнорируются во всех обработчиках.

Telegram не даёт боту запретить пользователю писать ему, поэтому бан — это outer-middleware
на диспетчере, которая молча отбрасывает любые апдейты (сообщения, нажатия кнопок, заявки
на вступление) от id из таблицы `banned`. Список кешируется в памяти и обновляется при
/ban и /unban. Отдельно /ban банит пользователя и в группе (ban_chat_member)."""
import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

from src import db

log = logging.getLogger("ban")
_cache: set[int] | None = None


def banned_ids() -> set[int]:
    global _cache
    if _cache is None:
        _cache = db.banned_ids()
    return _cache


def is_banned(user_id: int) -> bool:
    return user_id in banned_ids()


def ban(user_id: int, reason: str | None = None) -> None:
    db.ban_add(user_id, reason)
    banned_ids().add(user_id)
    log.info("ban user=%s reason=%r", user_id, reason)


def unban(user_id: int) -> None:
    db.ban_delete(user_id)
    banned_ids().discard(user_id)
    log.info("unban user=%s", user_id)


class BanMiddleware(BaseMiddleware):
    """Outer-middleware уровня Update: апдейты от забаненных не доходят до роутеров."""

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        user = data.get("event_from_user")
        if user is not None and user.id in banned_ids():
            return None
        return await handler(event, data)
