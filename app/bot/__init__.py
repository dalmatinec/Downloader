"""Админ-бот на aiogram."""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Dispatcher
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, TelegramObject

from .ui import LOGIN_STATES


class AdminOnly(BaseMiddleware):
    """Пускаем только владельцев из .env и админов из БД."""

    async def __call__(self, handler: Callable[[TelegramObject, dict], Awaitable[Any]],
                       event: TelegramObject, data: dict) -> Any:
        user = data.get("event_from_user")
        if user is None:
            return None
        cfg, db = data["cfg"], data["db"]
        if user.id in cfg.owner_ids or await db.is_admin(user.id):
            return await handler(event, data)
        if isinstance(event, Message) and event.chat.type == "private":
            await event.answer(f"⛔ Это закрытый бот.\nТвой ID: <code>{user.id}</code>")
        elif isinstance(event, CallbackQuery):
            await event.answer("⛔ Нет доступа", show_alert=True)
        return None


class ButtonResetsInput(BaseMiddleware):
    """Любая кнопка выводит из режима ввода (и отменяет незавершённый вход в аккаунт)."""

    async def __call__(self, handler, event: CallbackQuery, data: dict) -> Any:
        state: FSMContext | None = data.get("state")
        if state is not None:
            current = await state.get_state()
            if current:
                if current in LOGIN_STATES:
                    await data["mgr"].login_cancel(event.from_user.id)
                await state.clear()
        return await handler(event, data)


def setup_routers(dp: Dispatcher) -> None:
    from . import accounts, groups, menu, settings, slots

    dp.message.outer_middleware(AdminOnly())
    dp.callback_query.outer_middleware(AdminOnly())
    dp.callback_query.middleware(ButtonResetsInput())

    dp.include_router(settings.chat_router)   # события добавления бота в каналы
    dp.include_router(slots.router)
    dp.include_router(groups.router)
    dp.include_router(accounts.router)
    dp.include_router(settings.router)
    dp.include_router(menu.router)            # последним: /start и всё непонятное
