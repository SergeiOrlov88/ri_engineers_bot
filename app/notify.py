"""Отправка сообщений инженерам через Bot API нашего бота (не UCS!)."""
import logging

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .config import get_settings
from .service import Notice

log = logging.getLogger("notify")


def keyboard(buttons: list[tuple[str, str]]) -> InlineKeyboardMarkup | None:
    if not buttons:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d)] for t, d in buttons])


class Notifier:
    async def send_all(self, notices: list[Notice]) -> None:
        for n in notices:
            await self.send(n)

    async def send(self, n: Notice) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        pass


class BotNotifier(Notifier):
    def __init__(self, token: str) -> None:
        self.bot = Bot(token)

    async def send(self, n: Notice) -> None:
        try:
            await self.bot.send_message(n.telegram_id, get_settings().mark_mode(n.text)[:4000], reply_markup=keyboard(n.buttons))
        except Exception:
            # Результат уже сохранён в БД; недоставленное уведомление не должно ронять worker
            log.exception("notify failed for %s", n.telegram_id)

    async def close(self) -> None:
        await self.bot.session.close()


class MemoryNotifier(Notifier):
    def __init__(self) -> None:
        self.sent: list[Notice] = []

    async def send(self, n: Notice) -> None:
        self.sent.append(n)


def make_notifier() -> Notifier:
    token = get_settings().telegram_bot_token
    if not token:
        log.warning("TELEGRAM_BOT_TOKEN не задан — уведомления только в лог")
        return MemoryNotifier()
    return BotNotifier(token)
